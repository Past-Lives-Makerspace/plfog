"""import_planned_posts puts ready-made posts on the Content Calendar by the rules (#1457).

Dates are in 2030 so "a post whose day has passed goes up today" never fires: the specs see the
rule's own plan, whatever day they run.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.core.management import call_command

from membership.services.provisioning import provision_user_for_member
from social import uploads
from social.models import Submission
from tests.social.factories import make_post
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

D = datetime.date


class _Bucket:
    """Stands in for R2: remembers what was put, sends nothing."""

    def __init__(self) -> None:
        self.sizes: dict[str, int] = {}

    @property
    def keys(self) -> list[str]:
        return list(self.sizes)

    def put_object(self, **kwargs: Any) -> None:
        self.sizes[kwargs["Key"]] = len(kwargs["Body"])

    def head_object(self, **kwargs: Any) -> dict[str, int]:
        return {"ContentLength": self.sizes[kwargs["Key"]]}


@pytest.fixture
def bucket(r2, monkeypatch) -> _Bucket:
    fake = _Bucket()
    monkeypatch.setattr(uploads, "client", lambda: fake)
    return fake


@pytest.fixture
def poster():
    member = MemberFactory()
    provision_user_for_member(member)
    member.refresh_from_db()
    EmailAddress.objects.create(user=member.user, email="poster@pastlives.space", primary=False, verified=True)
    return member


def _run(tmp_path: Path, *posts: dict[str, Any]) -> None:
    image = tmp_path / "slide.png"
    image.write_bytes(b"\x89PNG fake")
    for post in posts:
        post.setdefault("files", [str(image)])
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"member": "poster@pastlives.space", "posts": list(posts)}))
    call_command("import_planned_posts", str(manifest))


def describe_import_planned_posts():
    def it_gives_each_post_a_day_of_its_own_when_one_is_near(tmp_path, bucket, poster):
        single = {"kind": "single", "first_starts_on": "2030-01-16"}
        _run(
            tmp_path,
            {**single, "caption": "Cup one"},
            {**single, "caption": "Cup two"},
            {**single, "caption": "Cup three"},
        )
        days = sorted(Submission.objects.values_list("scheduled_for", flat=True))
        assert days == [D(2030, 1, 6), D(2030, 1, 7), D(2030, 1, 8)]
        assert Submission.objects.get(caption="Cup two").boost_starts_on == D(2030, 1, 7)

    def it_shares_its_own_day_when_no_day_nearby_is_free(tmp_path, bucket, poster):
        for offset in range(3):
            make_post(status=Submission.Status.SCHEDULED, scheduled_for=D(2030, 1, 6 + offset))
        _run(tmp_path, {"kind": "single", "first_starts_on": "2030-01-16", "caption": "Cup four"})
        assert Submission.objects.get(caption="Cup four").scheduled_for == D(2030, 1, 6)

    def it_stops_a_class_boost_when_registration_closes(tmp_path, bucket, poster):
        # Wed Jan 16 2030, 6 PM, 48-hour cutoff: closes Mon Jan 14, 6 PM.
        _run(
            tmp_path,
            {
                "kind": "single",
                "first_starts_on": "2030-01-16",
                "registration_closes_at": "2030-01-14T18:00:00-08:00",
                "caption": "Make a Cup!",
            },
        )
        post = Submission.objects.get()
        assert post.scheduled_for == D(2030, 1, 6)
        assert (post.boost_starts_on, post.boost_ends_on) == (D(2030, 1, 6), D(2030, 1, 14))
        assert post.boost_budget_cents == 9 * 150
        assert post.plan_registration_closes_at is not None
        assert len(bucket.keys) == 1

    def it_posts_a_full_class_without_a_boost(tmp_path, bucket, poster):
        _run(tmp_path, {"kind": "single", "first_starts_on": "2030-01-16", "open_seats": 0, "caption": "Sushi"})
        post = Submission.objects.get()
        assert post.status == Submission.Status.SCHEDULED
        assert post.boost_budget_cents is None

    def it_stops_the_catalog_when_the_months_last_class_closes(tmp_path, bucket, poster):
        _run(
            tmp_path,
            {
                "kind": "catalog",
                "year": 2030,
                "month": 1,
                "registration_closes_at": "2030-01-17T22:00:00-08:00",
                "caption": "January classes",
            },
        )
        post = Submission.objects.get()
        assert (post.scheduled_for, post.boost_ends_on) == (
            D(2029, 12, 21),
            D(2030, 1, 17),
        )  # 25th, 24th, then a weekend

    def it_keeps_the_closing_time_when_a_manager_moves_the_post(tmp_path, bucket, poster):
        _run(
            tmp_path,
            {
                "kind": "single",
                "first_starts_on": "2030-01-16",
                "registration_closes_at": "2030-01-14T18:00:00-08:00",
                "caption": "Make a Cup!",
            },
        )
        post = Submission.objects.get()
        post.reschedule(D(2030, 1, 10))
        assert post.boost_ends_on == D(2030, 1, 14)

    def it_skips_a_post_already_on_the_calendar(tmp_path, bucket, poster):
        post = {"kind": "single", "first_starts_on": "2030-01-16", "caption": "Make a Cup!"}
        _run(tmp_path, dict(post))
        _run(tmp_path, dict(post))
        assert Submission.objects.count() == 1

    def it_skips_a_reworded_post_for_runs_a_live_post_already_covers(tmp_path, bucket, poster):
        # #39: Hand Embroidery 101 was filed a second time for the same Dec 12 and 19 runs, under new copy,
        # while the first post for them was already up on Instagram. Only the caption was compared.
        first = {"kind": "single", "first_starts_on": "2030-01-16", "last_starts_on": "2030-01-23"}
        _run(tmp_path, {**first, "caption": "Hand Embroidery 101\n\nLearn the basics."})
        Submission.objects.update(status=Submission.Status.POSTED)
        _run(tmp_path, {**first, "caption": "Hand Embroidery 101\r\n\r\nIn this 3-hour workshop, you'll learn."})
        assert Submission.objects.count() == 1

    def it_still_files_the_same_class_for_later_runs(tmp_path, bucket, poster):
        _run(tmp_path, {"kind": "single", "first_starts_on": "2030-01-16", "caption": "Make a Cup!\n\nJanuary."})
        _run(tmp_path, {"kind": "single", "first_starts_on": "2030-02-13", "caption": "Make a Cup!\n\nFebruary."})
        assert Submission.objects.count() == 2

    def it_files_runs_whose_only_post_was_declined(tmp_path, bucket, poster):
        post = {"kind": "single", "first_starts_on": "2030-01-16"}
        _run(tmp_path, {**post, "caption": "Make a Cup!\n\nOne."})
        Submission.objects.update(status=Submission.Status.DECLINED)
        _run(tmp_path, {**post, "caption": "Make a Cup!\n\nTwo."})
        assert Submission.objects.exclude(status=Submission.Status.DECLINED).count() == 1

    def it_refuses_a_member_it_cannot_find(tmp_path, bucket):
        from django.core.management.base import CommandError

        with pytest.raises(CommandError, match="No member"):
            _run(tmp_path, {"kind": "single", "first_starts_on": "2030-01-16", "caption": "x"})

    def it_refuses_a_kind_of_post_it_has_no_rule_for(tmp_path, bucket, poster):
        from django.core.management.base import CommandError

        with pytest.raises(CommandError, match="Unknown post kind"):
            _run(tmp_path, {"kind": "event", "caption": "x"})

    def it_keeps_a_full_class_unboosted_when_a_manager_moves_it(tmp_path, bucket, poster):
        # Review of #1478: moving re-planned the boost for any post with a rule, so a drag boosted it.
        _run(tmp_path, {"kind": "single", "first_starts_on": "2030-01-16", "open_seats": 0, "caption": "Sushi"})
        post = Submission.objects.get()
        post.reschedule(D(2030, 1, 8))
        post.refresh_from_db()
        assert post.scheduled_for == D(2030, 1, 8)
        assert (post.boost_budget_cents, post.boost_starts_on, post.boost_ends_on) == (None, None, None)


def describe_import_planned_posts_update():
    """--update refreshes posts already on the calendar from a re-rendered manifest (Morlock, 2026-12-05:
    the bead class renamed and every caption given the class's full description)."""

    def _manifest(tmp_path: Path, caption: str, slide: bytes, name: str = "beadwork.png") -> Path:
        image = tmp_path / name
        image.write_bytes(slide)
        post = {"kind": "single", "first_starts_on": "2030-01-16", "caption": caption, "files": [str(image)]}
        manifest = tmp_path / "manifest.json"
        manifest.write_text(json.dumps({"member": "poster@pastlives.space", "posts": [post]}))
        return manifest

    def it_replaces_the_caption_and_slide_of_the_matching_post_without_a_second_post(tmp_path, bucket, poster):
        call_command("import_planned_posts", str(_manifest(tmp_path, "beadwork", b"old slide")))
        post = Submission.objects.get()
        call_command(
            "import_planned_posts",
            str(_manifest(tmp_path, "Glass Beadmaking\n\nAbout it", b"a new, longer slide")),
            "--update",
        )
        assert Submission.objects.count() == 1
        post.refresh_from_db()
        asset = post.assets.get()
        assert post.caption == "Glass Beadmaking\n\nAbout it"
        assert (asset.size_bytes, bucket.sizes[asset.key]) == (19, 19)

    def it_matches_by_the_first_slides_file_name_so_two_classes_on_one_day_stay_apart(tmp_path, bucket, poster):
        call_command("import_planned_posts", str(_manifest(tmp_path, "beadwork", b"bead", "beadwork.png")))
        call_command("import_planned_posts", str(_manifest(tmp_path, "zoo", b"zoo", "zoo.png")))
        call_command(
            "import_planned_posts", str(_manifest(tmp_path, "Glass Beadmaking", b"bead", "beadwork.png")), "--update"
        )
        assert sorted(Submission.objects.values_list("caption", flat=True)) == ["Glass Beadmaking", "zoo"]

    def it_leaves_a_posted_post_alone(tmp_path, bucket, poster):
        call_command("import_planned_posts", str(_manifest(tmp_path, "beadwork", b"old")))
        Submission.objects.update(status=Submission.Status.POSTED)
        call_command("import_planned_posts", str(_manifest(tmp_path, "Glass Beadmaking", b"new")), "--update")
        assert Submission.objects.get().caption == "beadwork"

    def it_skips_a_manifest_post_with_no_match_on_the_calendar(tmp_path, bucket, poster, capsys):
        call_command("import_planned_posts", str(_manifest(tmp_path, "Glass Beadmaking", b"new")), "--update")
        assert Submission.objects.count() == 0
        assert "no match on the calendar" in capsys.readouterr().out

    def it_skips_a_post_whose_slide_count_changed(tmp_path, bucket, poster, capsys):
        call_command("import_planned_posts", str(_manifest(tmp_path, "beadwork", b"old")))
        manifest = json.loads(_manifest(tmp_path, "Glass Beadmaking", b"new").read_text())
        extra = tmp_path / "back.png"
        extra.write_bytes(b"back")
        manifest["posts"][0]["files"].append(str(extra))
        (tmp_path / "manifest.json").write_text(json.dumps(manifest))
        call_command("import_planned_posts", str(tmp_path / "manifest.json"), "--update")
        assert Submission.objects.get().caption == "beadwork"
        assert "1 slides on the calendar, 2 in the manifest" in capsys.readouterr().out

    def it_updates_the_months_catalog_matched_by_its_month(tmp_path, bucket, poster):
        cover = tmp_path / "book.png"
        cover.write_bytes(b"cover")
        catalog = {"kind": "catalog", "year": 2030, "month": 1, "caption": "January classes", "files": [str(cover)]}
        manifest = tmp_path / "catalog.json"
        manifest.write_text(json.dumps({"member": "poster@pastlives.space", "posts": [catalog]}))
        call_command("import_planned_posts", str(manifest))
        catalog["caption"] = "January classes at Past Lives"
        cover.write_bytes(b"a new cover")
        manifest.write_text(json.dumps({"member": "poster@pastlives.space", "posts": [catalog]}))
        call_command("import_planned_posts", str(manifest), "--update")
        post = Submission.objects.get()
        assert (post.caption, post.assets.get().size_bytes) == ("January classes at Past Lives", 11)
