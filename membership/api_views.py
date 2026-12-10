from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, cast

from allauth.account.models import EmailAddress
from django.db import transaction
from django.db.models import Prefetch
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from api.permissions import IsFogAdmin, IsFogAdminOrReadOnly, MayPublishWithoutAnnouncing
from core.api_views import _cleaned
from hub.forms import WikiPageApiEditForm, WikiPageCreateForm
from membership.models import (
    CommunityEvent,
    Guild,
    GuildAnnouncement,
    InvalidEventTransition,
    Member,
    MembershipPlan,
    WikiError,
    WikiPage,
    WikiPageQuerySet,
)
from membership.serializers import (
    CommunityEventSerializer,
    GuildAnnouncementSerializer,
    GuildSerializer,
    MemberSerializer,
    MembershipPlanSerializer,
    MemberWriteSerializer,
    WikiPageDetailSerializer,
    WikiPageSerializer,
)

if TYPE_CHECKING:
    from django.contrib.auth.models import User

# "instructor" is a permission now (granted via the member-edit Permissions tab), NOT a
# role — it must not be set through set-role, whose "instructor" branch also reset
# fog_role/status and so would silently demote an admin or reactivate a former member.
_VALID_ROLES = set(Member.FogRole.values) | {"guest"}


class MemberViewSet(viewsets.ModelViewSet):
    permission_classes: ClassVar = [IsFogAdmin]
    queryset = Member.objects.active().select_related("membership_plan", "user")
    http_method_names: ClassVar = ["get", "patch", "post", "head", "options"]

    def get_serializer_class(self) -> type[serializers.BaseSerializer]:
        if self.request.method == "PATCH":
            return MemberWriteSerializer
        return MemberSerializer

    def partial_update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        serializer = MemberWriteSerializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(MemberSerializer(instance).data)

    @action(detail=True, methods=["post"], url_path="set-role")
    def set_role(self, request: Request, pk: str | None = None) -> Response:
        instance = self.get_object()
        role = request.data.get("role", "")
        if role not in _VALID_ROLES:
            raise serializers.ValidationError({"role": f"Invalid role. Choose from: {sorted(_VALID_ROLES)}"})
        instance.apply_admin_role(role, granted_by=cast("User", request.user))
        return Response(MemberSerializer(instance).data)


class GuildViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes: ClassVar = [IsFogAdminOrReadOnly]
    queryset = (
        Guild.objects.filter(is_active=True, deleted_at__isnull=True)
        .select_related("guild_lead__user")
        .prefetch_related(
            Prefetch(
                "guild_lead__user__emailaddress_set",
                queryset=EmailAddress.objects.filter(primary=True),
                to_attr="_primary_emailaddresses",
            )
        )
    )
    serializer_class = GuildSerializer


class CommunityEventViewSet(viewsets.ModelViewSet):
    """``/api/v1/events/``: read for any member, write for admins.

    ``POST`` publishes (or schedules, for a future ``publish_at``) and announces exactly as
    the app's composer does. It takes one optional boolean beyond the stored fields,
    ``announce`` (default ``true``): ``false`` puts the event on the calendars without the
    member announcement, to be sent later with Announce now on Manage Events or the
    ``announce`` action. Only a caller who may administer events (``MayPublishWithoutAnnouncing``:
    an admin, a Calendar Administrator or a superuser) may send ``false``; anyone else gets a
    403 and nothing is created. The field is ignored on updates and never appears in a response.

    Before rolling back to a release without migration 0241, unpublish every held event
    (``announcement_held``): the older code has no hold, and its 15 minute #calendar
    announcer and reminders would announce them all.
    """

    permission_classes: ClassVar = [IsFogAdminOrReadOnly, MayPublishWithoutAnnouncing]
    serializer_class = CommunityEventSerializer
    # A draft (a copy, or an event taken down on Manage Events, #831) is nobody's to read here;
    # the other unpublished states keep the behaviour this API always had.
    queryset = (
        CommunityEvent.objects.exclude(moderation_state=CommunityEvent.ModerationState.DRAFT)
        .select_related("guild", "created_by")
        .order_by("-starts_at")
    )

    def perform_create(self, serializer: serializers.BaseSerializer) -> None:
        announce = serializer.validated_data.pop("announce")
        user = self.request.user
        event = serializer.save(created_by=user)
        event.schedule_or_go_live(actor=user, announce=announce)

    def perform_update(self, serializer: serializers.BaseSerializer) -> None:
        serializer.validated_data.pop("announce", None)
        serializer.save()

    @action(detail=True, methods=["post"], permission_classes=[IsFogAdmin])
    def sync(self, request: Request, pk: str | None = None) -> Response:
        """Re-push this event to Google Calendar and Discord. Idempotent."""
        event = self.get_object()
        event.schedule_or_go_live(actor=request.user)
        return Response(CommunityEventSerializer(event).data)

    @action(detail=True, methods=["post"], permission_classes=[IsFogAdmin])
    def announce(self, request: Request, pk: str | None = None) -> Response:
        """Fire the in-app, email, and Discord announcement without re-pushing to Google Calendar.

        A held event goes through ``announce_now``, so the hold is released with the send and
        a later Announce now on Manage Events sends nothing more. A held event that is not live
        yet is refused with a 400, as Announce now refuses it.
        """
        event = self.get_object()
        if not event.announcement_held:
            event.announce(actor=request.user)
        else:
            try:
                event.announce_now(actor=request.user)
            except InvalidEventTransition as exc:
                raise ValidationError({"detail": "Only a published event can be announced."}) from exc
        return Response(CommunityEventSerializer(event).data)


class GuildAnnouncementViewSet(viewsets.ModelViewSet):
    permission_classes: ClassVar = [IsFogAdminOrReadOnly]
    serializer_class = GuildAnnouncementSerializer
    queryset = GuildAnnouncement.objects.select_related("guild", "author").order_by("-published_at")

    def perform_create(self, serializer: serializers.BaseSerializer) -> None:
        announcement = serializer.save(
            author=self.request.user,
            moderation_state=GuildAnnouncement.ModerationState.PUBLISHED,
        )
        announcement.notify_members()


class MembershipPlanViewSet(viewsets.ModelViewSet):
    permission_classes: ClassVar = [IsFogAdmin]
    serializer_class = MembershipPlanSerializer
    queryset = MembershipPlan.objects.all().order_by("monthly_price")


#: What a token whose account has no member hears on a wiki write: a page needs an author.
NO_AUTHOR = "This token's account has no member to author the page."

#: Fields a page is filed under once and an edit never moves, as in the editor's Edit form.
FIXED_ON_EDIT = ("kind", "guild")
FIXED_ON_EDIT_REFUSAL = "{field} cannot be changed through the API. Send only title, body and note."


def _author(request: Request) -> Member:
    """The token's member, who a write is saved as; a superuser with no member is refused."""
    try:
        return cast("User", request.user).member
    except Member.DoesNotExist as exc:
        raise PermissionDenied(NO_AUTHOR) from exc


class WikiPageViewSet(viewsets.ReadOnlyModelViewSet):
    """``/api/v1/wiki/``: list, read, create and edit Member Wiki pages, for fog admins only (#1567).

    Every write goes through the editor's own form and model methods, so a page made here
    matches one saved in the editor: ``POST`` runs :class:`hub.forms.WikiPageCreateForm`
    then :meth:`WikiPageQuerySet.create_page` (first revision, ``WIKI_PAGE_CREATED`` activity),
    ``PATCH`` runs :class:`hub.forms.WikiPageApiEditForm` then :meth:`WikiPage.apply_edit`
    (a revision of the page before the edit). Bodies are cleaned by ``sanitize_wiki_submission``
    as the editor's are: HTML through ``sanitize_wiki_html``, anything else stored as plain
    text, never converted from Markdown. ``POST <pk>/image/`` stores one photo through
    :meth:`WikiPage.store_body_image`, the editor's image button, and answers its ``src``.
    Writes are saved as the token's member. Admins publish directly: no held proposals.
    """

    permission_classes: ClassVar = [IsFogAdmin]
    http_method_names: ClassVar = ["get", "post", "patch", "head", "options"]

    def get_queryset(self) -> WikiPageQuerySet:
        """Newest edit first. The list leaves archived pages out and reads ``?guild=`` and ``?kind=``."""
        queryset = WikiPage.objects.order_by("-updated_at", "pk")
        if self.action != "list":
            return queryset
        queryset = queryset.not_archived()
        params = self.request.query_params
        guild = params.get("guild")
        if guild:
            if not guild.isdigit():
                raise ValidationError({"guild": f"Unknown guild {guild!r}. Use a guild id."})
            queryset = queryset.filter(guild_id=int(guild))
        kind = params.get("kind")
        if kind:
            if kind not in WikiPage.Kind.values:
                raise ValidationError(
                    {"kind": f"Unknown kind {kind!r}. Use one of: {', '.join(WikiPage.Kind.values)}."}
                )
            queryset = queryset.filter(kind=kind)
        return queryset

    def get_serializer_class(self) -> type[serializers.BaseSerializer]:
        if self.action == "list":
            return WikiPageSerializer
        return WikiPageDetailSerializer

    def _answer(self, page: WikiPage, code: int) -> Response:
        """The page as saved now, in the read shape."""
        return Response(WikiPageDetailSerializer(page, context=self.get_serializer_context()).data, status=code)

    def create(self, request: Request) -> Response:
        """Create a page from ``title``, ``kind``, ``guild`` (blank is space wide) and ``body`` HTML."""
        author = _author(request)
        form = WikiPageCreateForm(request.data, scope_guilds=list(Guild.objects.order_by("name")))
        data = _cleaned(form)
        try:
            with transaction.atomic():
                page = WikiPage.objects.create_page(
                    title=data["title"],
                    kind=data["kind"],
                    author=author,
                    guild=data["guild"],
                    body=data["body"],
                )
        except WikiError as refusal:
            # A live page with this title already exists in this scope: the editor's message.
            raise ValidationError({"title": [str(refusal)]}) from refusal
        return self._answer(page, status.HTTP_201_CREATED)

    def partial_update(self, request: Request, pk: str | None = None) -> Response:
        """Change ``title`` and/or ``body``, with an optional history ``note``; a revision is written.

        ``kind`` or ``guild`` in the request is a 400 naming the field rather than a silent
        no-op: the editor's Edit form offers neither.
        """
        page = self.get_object()
        author = _author(request)
        fixed = [field for field in FIXED_ON_EDIT if field in request.data]
        if fixed:
            raise ValidationError({field: [FIXED_ON_EDIT_REFUSAL.format(field=field)] for field in fixed})
        data = _cleaned(WikiPageApiEditForm(request.data, page=page))
        try:
            with transaction.atomic():
                page.apply_edit(
                    editor=author,
                    # What the editor computes for an admin: every page but an Official one.
                    editor_may_verify=page.status != WikiPage.Status.OFFICIAL,
                    title=data["title"],
                    body=data["body"],
                    note=data["note"],
                )
        except WikiError as refusal:
            raise ValidationError({"detail": str(refusal)}) from refusal
        return self._answer(page, status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def image(self, request: Request, pk: str | None = None) -> Response:
        """Store the ``image`` file as the editor's image button does and answer the ``src`` a body takes."""
        page = self.get_object()
        upload = request.FILES.get("image")
        if upload is None:
            raise ValidationError({"image": ["No file provided."]})
        try:
            # Refused before anything is stored, as an edit of an archived page is refused.
            page.refuse_if_archived()
        except WikiError as refusal:
            raise ValidationError({"detail": str(refusal)}) from refusal
        try:
            src = WikiPage.store_body_image(upload)
        except WikiError as refusal:
            raise ValidationError({"image": [str(refusal)]}) from refusal
        return Response({"src": src}, status=status.HTTP_201_CREATED)
