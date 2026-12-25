from allauth.account.views import EmailView, RequestLoginCodeView
from django.conf import settings
from django.contrib import admin
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import include, path, re_path
from django.views.generic import RedirectView

from hub.own_password import ConfirmByCodeView, ConfirmByPasswordView, ConfirmBySendingCodeView
from plfog.admin_login import install_admin_login_redirect
from plfog.admin_views import (
    invite_member,
    member_aliases,
    member_aliases_add,
    member_aliases_remove,
    member_aliases_set_primary,
    member_aliases_toggle_verified,
)
from plfog.password_sign_in import choose_password

# Swap the stock admin password login for a redirect/deny. MUST run before
# admin.site.urls is evaluated below (AdminSite.get_urls binds self.login then).
install_admin_login_redirect()

# Custom admin URLs must be before admin.site.urls
admin_custom_urls = [
    path("admin/membership/member/invite/", invite_member, name="admin_invite_member"),
    path(
        "admin/members/<int:pk>/aliases/",
        member_aliases,
        name="admin_member_aliases",
    ),
    path(
        "admin/members/<int:pk>/aliases/add/",
        member_aliases_add,
        name="admin_member_aliases_add",
    ),
    path(
        "admin/members/<int:pk>/aliases/<int:email_pk>/remove/",
        member_aliases_remove,
        name="admin_member_aliases_remove",
    ),
    path(
        "admin/members/<int:pk>/aliases/<int:email_pk>/set-primary/",
        member_aliases_set_primary,
        name="admin_member_aliases_set_primary",
    ),
    path(
        "admin/members/<int:pk>/aliases/<int:email_pk>/toggle-verified/",
        member_aliases_toggle_verified,
        name="admin_member_aliases_toggle_verified",
    ),
]


class HubEmailView(EmailView):
    """Override allauth's email management view to redirect into the hub's User Settings page.

    POSTs (add, make primary, re-send, remove) still run through allauth's
    EmailView logic; only the success_url and GET rendering change so the user
    always lands on /settings/?tab=account (the Manage Email Addresses card's home
    after the Emails tab folded into Account) instead of the legacy themed page.
    """

    # Always land back on the Account tab (beside the email card) after
    # add/primary/resend/remove so the user's context is preserved instead of
    # bouncing them to Profile.
    success_url = "/settings/?tab=account"

    def get(self, request: HttpRequest, *args: object, **kwargs: object) -> HttpResponse:
        return redirect("/settings/?tab=account")


class SeededRequestLoginCodeView(RequestLoginCodeView):
    """Override allauth's request-login-code view to honor ``?email=`` prefill.

    allauth's :class:`~allauth.account.views.RequestLoginCodeView` has no
    ``get_initial``, so the ``?email=`` query string the "Send login invite" email
    points at is otherwise ignored. Seeding the initial here makes the first-time
    sign-in seamless: the member lands on the page with their address already filled
    and just requests a code.
    """

    def get_initial(self) -> dict[str, object]:
        initial = super().get_initial()
        email = self.request.GET.get("email", "")
        if email:
            initial["email"] = email
        return initial


urlpatterns = admin_custom_urls + [
    path("admin/", admin.site.urls),
    # Must precede the allauth include so our overrides win URL resolution.
    path("accounts/email/", HubEmailView.as_view(), name="account_email"),
    path("accounts/login/code/", SeededRequestLoginCodeView.as_view(), name="account_request_login_code"),
    # Set your password (#1659): under /accounts/ so every host serves it and no gate blocks it.
    path("accounts/password/choose/", choose_password, name="account_choose_password"),
    # Confirm It's You, before a member changes their password (#1844): allauth's steps in the portal's look.
    path("accounts/reauthenticate/", ConfirmByPasswordView.as_view(), name="account_reauthenticate"),
    path(
        "accounts/reauthenticate/code/",
        ConfirmBySendingCodeView.as_view(),
        name="account_request_reauthentication_code",
    ),
    path(
        "accounts/reauthenticate/code/confirm/",
        ConfirmByCodeView.as_view(),
        name="account_confirm_reauthentication_code",
    ),
    # One way to change a password, Settings (#1844), and one way back in without it, a login code: allauth's
    # own pages would change it with no proof and no email.
    re_path(
        r"^accounts/password/(?:set|change)/$",
        RedirectView.as_view(pattern_name="hub_own_password"),
    ),
    re_path(r"^accounts/password/reset/", RedirectView.as_view(url="/accounts/login/")),
    path("accounts/", include("allauth.urls")),
    path("billing/", include("billing.urls")),
    path("classes/", include("classes.urls")),
    path("kiln/", include("kiln.urls")),
    path("hq/", include("hq.urls")),
    path("polls/", include("polls.urls")),
    path("facility-tours/", include("tours.urls")),
    path("hours/", include("hours.urls")),
    path("social-media/", include("social.urls")),
    path("sell/", include("sell.urls")),
    # A piece's public page, the address its QR label carries (#1484); the members host sends it to the classes host.
    path("p/", include("sell.public_urls")),
    # Shop pages (#1609): an artist's pieces and every Listed artist's; the members host sends them to the classes host.
    path("shop/", include("sell.shop_urls")),
    # The visitor's tour pages: only on tours.pastlives.space, whose root is the booking page (#948).
    path("tour/", include("tours.public_urls")),
    # The front desk kiosk on the same host, for a device holding the kiosk key (#950).
    path("kiosk/", include("tours.kiosk_urls")),
    path("account/", include("classes.account.urls", namespace="account")),
    # Old class pages from the Drupal site that used to live at classes.pastlives.space.
    path("", include("classes.legacy_urls")),
    # OpenID Connect provider — the Knowledge Base sends members here to sign in, and reads the
    # claims in core/oidc.py. Mounted always; with no OIDC_RSA_PRIVATE_KEY the OIDC endpoints
    # refuse to issue anything, and with no Application row there is no client to authorise.
    path("o/", include("oauth2_provider.urls", namespace="oauth2_provider")),
    path("api/v1/", include("plfog.api_urls")),
    # Member hub
    path("", include("hub.urls")),
    path("", include("core.urls")),
]

# Local dev only: serve uploaded files from MEDIA_ROOT when no R2 bucket is configured, so class photos
# show on this machine (Edit Layout crops one in the browser). ``static()`` returns nothing unless DEBUG
# is on, and production stores uploads on R2 with absolute URLs, so this adds no route there. First, so
# the catch-all includes above never see /media/.
if settings.DEBUG:
    from django.conf.urls.static import static

    urlpatterns = [*static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT), *urlpatterns]
