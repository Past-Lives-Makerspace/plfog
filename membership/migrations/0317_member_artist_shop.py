"""An artist's shop address and shop setting (#1609), and a shop address for every current artist."""

from django.conf import settings
from django.db import migrations, models
from django.utils.text import slugify


ARTIST_SLUG = models.SlugField(
    blank=True,
    db_default="",
    help_text="This artist's shop address, /shop/<artist_slug>/ (#1609). Set once they are an artist on a piece.",
    max_length=255,
)
SHOP_VISIBILITY = models.CharField(
    choices=[("listed", "Listed"), ("unlisted", "Unlisted"), ("off", "Off")],
    db_default="listed",
    default="listed",
    help_text=(
        "Listed: the shop page and the Past Lives shop. Unlisted: the shop page by its link only. "
        "Off: no shop page; pieces sell by their QR labels alone."
    ),
    max_length=10,
)


def mint_artist_slugs(apps, schema_editor) -> None:
    """Give every member already an artist on a piece a shop address, as ``Member.ensure_artist_slug`` does."""
    Member = apps.get_model("membership", "Member")
    PieceArtist = apps.get_model("sell", "PieceArtist")
    artist_ids = PieceArtist.objects.values_list("member_id", flat=True).distinct()
    # A deleted account gets no address, as deletion clears one (#1609).
    for member in Member.objects.filter(pk__in=artist_ids, artist_slug="", deleted_at__isnull=True).order_by("pk"):
        base = slugify(member.preferred_name or member.full_legal_name) or f"artist-{member.pk}"
        slug = base
        n = 1
        while Member.objects.filter(artist_slug=slug).exclude(pk=member.pk).exists():
            n += 1
            slug = f"{base}-{n}"
        member.artist_slug = slug
        member.save(update_fields=["artist_slug"])


def clear_artist_slugs(apps, schema_editor) -> None:
    """Undo :func:`mint_artist_slugs`: no member has a shop address."""
    Member = apps.get_model("membership", "Member")
    Member.objects.exclude(artist_slug="").update(artist_slug="")


class Migration(migrations.Migration):
    dependencies = [
        ("membership", "0316_merge_your_work_and_work_capability"),
        ("sell", "0005_piece_price_is_shelf_price"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # Plain ADD COLUMN, as 0288: Django's AddField makes SQLite rebuild the member table from the
        # migration state, which forgot can_self_approve_discounts (0284) while its column stays, so a
        # rebuild would drop it. Each column keeps a database default, so the release still serving
        # while this migrates inserts members without naming it (STANDARDS section 10).
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(model_name="member", name="artist_slug", field=ARTIST_SLUG),
                migrations.AddField(model_name="member", name="shop_visibility", field=SHOP_VISIBILITY),
            ],
            database_operations=[
                migrations.RunSQL(
                    sql="ALTER TABLE membership_member ADD COLUMN artist_slug varchar(255) DEFAULT '' NOT NULL",
                    reverse_sql="ALTER TABLE membership_member DROP COLUMN artist_slug",
                ),
                migrations.RunSQL(
                    sql="ALTER TABLE membership_member ADD COLUMN shop_visibility varchar(10) DEFAULT 'listed' NOT NULL",
                    reverse_sql="ALTER TABLE membership_member DROP COLUMN shop_visibility",
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="member",
            constraint=models.UniqueConstraint(
                condition=models.Q(("artist_slug", ""), _negated=True),
                fields=("artist_slug",),
                name="uq_member_artist_slug",
            ),
        ),
        migrations.RunPython(mint_artist_slugs, clear_artist_slugs),
    ]
