from __future__ import annotations

from typing import Any, ClassVar

from rest_framework import serializers

from membership.models import (
    CommunityEvent,
    Guild,
    GuildAnnouncement,
    Member,
    MembershipPlan,
    WikiPage,
)


class MembershipPlanSerializer(serializers.ModelSerializer):
    class Meta:
        model = MembershipPlan
        fields: ClassVar = ["id", "name", "monthly_price", "deposit_required", "notes", "created_at"]
        read_only_fields: ClassVar = ["id", "created_at"]


class MemberSerializer(serializers.ModelSerializer):
    display_name = serializers.CharField(read_only=True)
    primary_email = serializers.CharField(read_only=True)
    membership_plan_name = serializers.CharField(source="membership_plan.name", read_only=True)

    class Meta:
        model = Member
        fields: ClassVar = [
            "id",
            "display_name",
            "primary_email",
            "preferred_name",
            "full_legal_name",
            "status",
            "fog_role",
            "member_type",
            "membership_plan",
            "membership_plan_name",
            "join_date",
            "show_in_directory",
            "notes",
            "created_at",
        ]
        read_only_fields: ClassVar = [
            "id",
            "display_name",
            "primary_email",
            "full_legal_name",
            "member_type",
            "fog_role",
            "join_date",
            "created_at",
        ]


class MemberWriteSerializer(serializers.ModelSerializer):
    """Writable subset for admin patches. Changes to status/plan may be overwritten by airtable_pull."""

    class Meta:
        model = Member
        fields: ClassVar = ["status", "membership_plan", "notes", "show_in_directory"]


class GuildLeadSummarySerializer(serializers.Serializer):
    """Minimal read-only representation of a guild lead."""

    id = serializers.IntegerField(read_only=True)
    display_name = serializers.CharField(read_only=True)
    primary_email = serializers.CharField(read_only=True)


class GuildSerializer(serializers.ModelSerializer):
    guild_lead = GuildLeadSummarySerializer(read_only=True)

    class Meta:
        model = Guild
        fields: ClassVar = [
            "id",
            "name",
            "slug",
            "is_active",
            "guild_lead",
            "about",
            "contact_email",
            "website_url",
            "created_at",
        ]
        read_only_fields: ClassVar = ["id", "slug", "created_at"]


#: The value CommunityEvent.EventType.COMMUNITY stored before #512 part 6; the API still reads it.
LEGACY_EVENT_TYPE = "community"


class CommunityEventSerializer(serializers.ModelSerializer):
    guild_name = serializers.CharField(source="guild.name", read_only=True, default=None)
    # Create only, never stored or echoed: ``false`` publishes without the member announcement
    # (``api.permissions.MayPublishWithoutAnnouncing`` admits it from events administrators alone).
    announce = serializers.BooleanField(write_only=True, required=False, default=True)

    class Meta:
        model = CommunityEvent
        fields: ClassVar = [
            "id",
            "title",
            "event_type",
            "guild",
            "guild_name",
            "starts_at",
            "ends_at",
            "location",
            "space_open",
            "space_note",
            "description",
            "rsvp_goal",
            "pitch",
            "recurrence",
            "moderation_state",
            "google_calendar_target",
            "publish_at",
            "remind_7d",
            "remind_3d",
            "remind_1d",
            "notify_happening_now",
            "announce",
            "sync_state",
            "discord_sync_state",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields: ClassVar = [
            "id",
            "moderation_state",
            "sync_state",
            "discord_sync_state",
            "created_by",
            "created_at",
            "updated_at",
        ]

    def to_internal_value(self, data: Any) -> Any:
        """Read ``event_type="community"`` as ``"event"``: the stored value before #512 part 6.

        Callers outside the app (FOG_API_TOKEN scripts) may still send the old value, so it keeps
        working and is stored as the new one. Reads only ever say ``"event"``.
        """
        if hasattr(data, "get") and data.get("event_type") == LEGACY_EVENT_TYPE:
            data = data.copy()
            data["event_type"] = CommunityEvent.EventType.COMMUNITY.value
        return super().to_internal_value(data)

    def update(self, instance: CommunityEvent, validated_data: dict[str, Any]) -> CommunityEvent:
        """Save the edit without putting old Google or Discord ids back (:meth:`CommunityEvent.save_edit`)."""
        for name, value in validated_data.items():
            setattr(instance, name, value)
        instance.save_edit()
        return instance

    def validate_google_calendar_target(self, target: str) -> str:
        """Refuse a change of calendar the event's Google copy cannot take, as the composer does (#1953)."""
        from core.integrations.google_calendar import audience_hold

        if self.instance is not None and target != self.instance.google_calendar_target:
            hold = audience_hold(self.instance)
            if hold:
                raise serializers.ValidationError(hold)
        return target

    def validate(self, attrs: dict) -> dict:
        instance = self.instance
        event_type = attrs.get("event_type", instance.event_type if instance else CommunityEvent.EventType.COMMUNITY)
        guild = attrs.get("guild", instance.guild if instance else None)
        # The same rule the DB check constraint enforces (ck_communityevent_guild_matches_type),
        # kept in step with it deliberately: a meeting and a studio-hours block cannot exist
        # without a guild, a lead_meeting is makerspace wide so it must not carry one, and a
        # plain event may go either way — that last case is what lets a guild host something
        # for the public. Drifting from the constraint here would refuse over the API exactly
        # the events the app now creates routinely.
        guild_required_types = {CommunityEvent.EventType.GUILD_MEETING, CommunityEvent.EventType.STUDIO_HOURS}
        if event_type in guild_required_types and guild is None:
            raise serializers.ValidationError(
                {"guild": "A guild is required for guild_meeting and studio_hours events."}
            )
        if event_type == CommunityEvent.EventType.LEAD_MEETING and guild is not None:
            raise serializers.ValidationError({"guild": "A lead_meeting event must not have a guild."})
        starts_at = attrs.get("starts_at")
        ends_at = attrs.get("ends_at")
        if starts_at and ends_at and ends_at <= starts_at:
            raise serializers.ValidationError({"ends_at": "ends_at must be after starts_at."})
        if instance is not None and any(
            name in attrs and attrs[name] != getattr(instance, name) for name in ("starts_at", "ends_at", "recurrence")
        ):
            from core.integrations.google_calendar import schedule_hold

            hold = schedule_hold(instance)
            if hold:
                raise serializers.ValidationError({"starts_at": hold})
        return attrs


class GuildAnnouncementSerializer(serializers.ModelSerializer):
    guild_name = serializers.CharField(source="guild.name", read_only=True)
    author_name = serializers.CharField(source="author.member.display_name", read_only=True, default=None)

    class Meta:
        model = GuildAnnouncement
        fields: ClassVar = [
            "id",
            "guild",
            "guild_name",
            "author",
            "author_name",
            "title",
            "body",
            "expires_at",
            "send_email",
            "discord_channel",
            "moderation_state",
            "published_at",
            "updated_at",
        ]
        read_only_fields: ClassVar = [
            "id",
            "author",
            "author_name",
            "moderation_state",
            "published_at",
            "updated_at",
        ]


class WikiPageSerializer(serializers.ModelSerializer):
    """One Member Wiki page as ``/api/v1/wiki/`` lists it (#1567); ``url`` is the page's own address."""

    url = serializers.SerializerMethodField()

    class Meta:
        model = WikiPage
        fields: ClassVar = ["id", "slug", "title", "kind", "guild", "status", "url", "updated_at"]
        read_only_fields: ClassVar = fields

    def get_url(self, page: WikiPage) -> str:
        """The reading page's full address, so a script can link straight to it."""
        return self.context["request"].build_absolute_uri(page.get_absolute_url())


class WikiPageDetailSerializer(WikiPageSerializer):
    """One page with its stored body HTML, for a read and for the answer to a write."""

    class Meta(WikiPageSerializer.Meta):
        fields: ClassVar = [*WikiPageSerializer.Meta.fields, "body"]
        read_only_fields: ClassVar = fields
