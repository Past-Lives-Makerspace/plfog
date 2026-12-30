"""Django settings for plfog - Past Lives Makerspace."""

import importlib.util
import os
import sys
from pathlib import Path

import dj_database_url
import sentry_sdk
from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber
from django.core.exceptions import ImproperlyConfigured
from django.templatetags.static import static
from django.urls import reverse_lazy

BASE_DIR = Path(__file__).resolve().parent.parent

# Which deployment this process is: Sentry tags events with it, and the tour script reads it.
# The default follows DJANGO_DEBUG so local dev and production need no new variable. An
# unknown value refuses to boot rather than guess.
_ENVIRONMENT_NAMES = ("development", "production")
ENVIRONMENT = (
    os.environ.get(
        "ENVIRONMENT", "development" if os.environ.get("DJANGO_DEBUG", "True").lower() == "true" else "production"
    )
    .strip()
    .lower()
)
if ENVIRONMENT not in _ENVIRONMENT_NAMES:
    raise ImproperlyConfigured(f"ENVIRONMENT must be one of {_ENVIRONMENT_NAMES}, not {ENVIRONMENT!r}.")

# Sentry
SENTRY_DSN = os.environ.get("SENTRY_DSN", "")
if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        environment=ENVIRONMENT,
        traces_sample_rate=0.1,
        send_default_pii=True,
        # recursive=True because the default scrubber only walks the TOP level of a frame's
        # locals. The biometric views keep the parsed request body in a local called `data`,
        # and `data["secret"]` is a live bearer token at the moment a 500 is raised (the
        # rotation has not committed yet). Naming the flat locals `secret` is not enough on
        # its own: the nested copy rides along untouched unless the scrubber recurses.
        # "door_code" (#813): the building door code is a POST field of the Change save and a
        # local on Home, and the default denylist does not know the name.
        # "api_token_key" (#1792): a fresh API key on Settings > API, held only under that name in
        # hub.api_token, user_settings and the template context (hub.api_token.KEY_NAME).
        # "new_password1" and "new_password2" (#1844): the POST fields of a new password, which
        # the default denylist's "password" does not match.
        event_scrubber=EventScrubber(
            denylist=[*DEFAULT_DENYLIST, "door_code", "api_token_key", "new_password1", "new_password2"],
            recursive=True,
        ),
    )

# Healthchecks ping URL for a cron run (core/healthchecks.py). Set on each Render cron service
# separately, one check per cron; blank (local dev, tests, the web service) pings nothing. The URL
# is a secret, so it lives only in the Render dashboard.
HEALTHCHECKS_PING_URL = os.environ.get("HEALTHCHECKS_PING_URL", "").strip()

# The leadership errors channel's Discord webhook (core/error_alerts.py, #1693): every ERROR log
# record on the web service and both crons posts there, grouped and at most once per 6 hours per
# kind of error. A secret, so it lives only in the Render dashboard; blank (local dev, tests) posts nothing.
ERROR_ALERTS_WEBHOOK_URL = os.environ.get("ERROR_ALERTS_WEBHOOK_URL", "").strip()

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "django-insecure-dev-key-change-in-production")
DEBUG = os.environ.get("DJANGO_DEBUG", "True").lower() == "true"
ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
# Render.com sets RENDER_EXTERNAL_HOSTNAME automatically; include it when present.
_render_hostname = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
if _render_hostname:
    ALLOWED_HOSTS.append(_render_hostname)
    print(f"[plfog] RENDER_EXTERNAL_HOSTNAME={_render_hostname} added to ALLOWED_HOSTS")
else:
    print("[plfog] RENDER_EXTERNAL_HOSTNAME not set")
print(f"[plfog] Final ALLOWED_HOSTS={ALLOWED_HOSTS}")

CSRF_TRUSTED_ORIGINS = (
    os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if os.environ.get("CSRF_TRUSTED_ORIGINS") else []
)
CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_SECURE = not DEBUG
# A login lasts 90 days from the last visit (#1845, core/login_sessions.py). SESSION_COOKIE_AGE stays Django's
# two weeks for visitors who are not logged in. Changing this number leaves logins already made at the old
# one, which then reads as chosen on purpose.
LOGIN_SESSION_AGE = 60 * 60 * 24 * 90
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Cross-subdomain cookies. COOKIE_DOMAIN=.pastlives.space would let a member logged in
# on members.pastlives.space be recognized on classes.pastlives.space (and vice versa).
# Production and local dev leave it unset, so each host keeps its own login.
_cookie_domain = os.environ.get("COOKIE_DOMAIN", "").strip()
if _cookie_domain:
    SESSION_COOKIE_DOMAIN = _cookie_domain
    CSRF_COOKIE_DOMAIN = _cookie_domain

# The 90-day cookie that keeps where a class visitor came from (core.visit_source). Production shares it
# across pastlives.space's subdomains, so a visitor who lands on one portal host and signs up on another
# keeps their source; it carries no login. Elsewhere it stays on its own host. ATTRIBUTION_COOKIE_DOMAIN
# overrides either; set it blank for host-only.
ATTRIBUTION_COOKIE_DOMAIN = (
    os.environ.get("ATTRIBUTION_COOKIE_DOMAIN", ".pastlives.space" if ENVIRONMENT == "production" else "").strip()
    or None
)

# Theme-persistence cookie. Written client-side by the theme toggle (see
# templates/hub/base.html) so an explicit light/dark choice follows the member
# across subdomains of the same registrable domain — the member hub and
# classes.pastlives.space both live on .pastlives.space. It is separate from
# COOKIE_DOMAIN so the theme can span subdomains without the session doing so.
# Empty (the default, and production today) → host-only cookie, correct for local
# dev (pastlives.test); set THEME_COOKIE_DOMAIN=.pastlives.space to share it.
THEME_COOKIE_DOMAIN = os.environ.get("THEME_COOKIE_DOMAIN", "").strip()

# Surface routing. PUBLIC_HOSTS is the set of hostnames that serve the public
# class catalog only; every other host serves the full member application.
# MEMBER_HOST is where the public surface redirects /accounts/* requests so
# allauth sessions always land on the members domain.
PUBLIC_HOSTS = [
    h.strip().lower() for h in os.environ.get("PUBLIC_HOSTS", "classes.pastlives.space").split(",") if h.strip()
]
# Retired public hosts. A GET or HEAD here 301s to the same path on BOOK_BASE_URL, so old
# links and bookmarks land on the class site. Any other method is served as the public
# surface instead, so a form opened before the move still submits and nothing that POSTs
# here is lost to a redirect. A host that is also in PUBLIC_HOSTS is served, not
# redirected: retiring a host is taking it out of PUBLIC_HOSTS. Auto-added to ALLOWED_HOSTS.
PUBLIC_REDIRECT_HOSTS = [
    h.strip().lower() for h in os.environ.get("PUBLIC_REDIRECT_HOSTS", "book.pastlives.space").split(",") if h.strip()
]
ALLOWED_HOSTS += [h for h in PUBLIC_REDIRECT_HOSTS if h not in ALLOWED_HOSTS]
MEMBER_HOST = os.environ.get("MEMBER_HOST", "members.pastlives.space").strip().lower()
# Absolute base URL of the members surface, used to build cross-surface links
# from the public catalog (e.g. the admin/teach "Manage" buttons). Defaults to
# https://<MEMBER_HOST>; override in local dev (e.g. http://localhost:8000) so
# the cross-host links are reachable from book.localhost too.
MEMBER_BASE_URL = os.environ.get("MEMBER_BASE_URL", f"https://{MEMBER_HOST}").rstrip("/")
# External MediaWiki knowledge base. The "Wiki" sidebar link opens this in a new tab;
# the native how-it-works guides live on the in-app Help page instead. Blank hides the link.
MAKERSPACE_WIKI_URL = os.environ.get("MAKERSPACE_WIKI_URL", "https://wiki.pastlives.space").rstrip("/")
# The Knowledge Base — PLM's governance and policy library. It runs as its own Django app on its
# own server with its own access tiers, so this is only the way in: the sidebar entry links here,
# and the member arrives already signed in because the KB takes its identity from this app over
# OpenID Connect (see OAUTH2_PROVIDER below). Blank hides the sidebar entry.
#
# The default is the real address, like MAKERSPACE_WIKI_URL above, because this is a public URL a
# member's browser is sent to and not a secret. It defaulted to blank once, and the entry was
# therefore invisible in production until an environment variable arrived that never did — the
# value was declared in render.yaml, which only reaches a service whose blueprint is applied.
# Shipping the address in the repository removes that dependency: deploying the code deploys the
# link. An environment variable still wins, which is how a preview points somewhere else.
#
# Named rather than inlined so a spec can assert it is a real address: the bug this fixes was
# invisible to every existing test, because each one sets the value it is about to assert on.
#
# This is the ONLY place the address is written. render.yaml deliberately does not carry a copy,
# because a copy there wins on production the moment a blueprint is applied and a drift between
# the two would take effect in the order nobody expects.
#
# The KB's own hostname, live since 2026-09-22. It still answers on the sslip.io address it was
# built at, and that name stays on the certificate and in the OIDC app's redirect URIs, so a
# member holding an old link is not turned away — but this is the address the portal hands out.
DEFAULT_KNOWLEDGE_BASE_URL = "https://kb.pastlives.space"
KNOWLEDGE_BASE_URL = os.environ.get("KNOWLEDGE_BASE_URL", DEFAULT_KNOWLEDGE_BASE_URL).rstrip("/")
MEMBER_ONLY_PATH_PREFIXES: tuple[str, ...] = (
    "/admin/",
    "/billing/",
    "/classes/admin/",
    "/classes/teach/",
    "/facility-tours/",
    "/feedback/",
    "/find-account/",
    "/guilds/",
    "/hq/",
    "/kiln/",
    # The wiki sticker short link. Reachable pre-login on the members host (that is the
    # whole point of a QR on a machine), but it must not resolve on the book surface.
    "/m/",
    "/members/",
    "/polls/",
    "/push/",
    "/restart-login/",
    "/sell/",
    "/settings/",
    "/site-migration/",
    "/social-media/",
    "/tab/",
    "/wiki/",
)

# #409: the only book-surface paths a locked-out (former, or by setting suspended) member may
# reach while signed in. MEMBER_ONLY_PATH_PREFIXES above is a blocklist, so without this the
# shared session would open hub pages, /api/ and the Knowledge Base sign-in (/o/) on book.
# Everything else redirects to /accounts/locked/ (core.middleware.MemberLockoutMiddleware).
# /classes/admin/ and /classes/teach/ stay 404 on book through the blocklist.
LOCKED_OUT_BOOK_PATH_PREFIXES: tuple[str, ...] = (
    "/classes/",
    "/account/",
    "/accounts/",
    "/static/",
    "/media/",
    "/health/",
    # The changelog's entries (#1436), which the lockout page's version badge loads.
    "/changelog/",
    # A piece's public page (#1484), which anyone signed out may open from its QR label.
    "/p/",
    # The shop pages (#1609), which anyone signed out may open from an artist's link.
    "/shop/",
)
# Carved back out of the allowlist above: registration management (mark paid, remove, move,
# promote, payment links) lives under bare /classes/registrations/ and is driven from the
# members host. Its permission check reads roles, not status, so a former admin or instructor
# signed in on book could otherwise still run it.
LOCKED_OUT_BOOK_BLOCKED_PREFIXES: tuple[str, ...] = ("/classes/registrations/",)

# Paths that only exist on the public/book surface. Requests to these on the
# members host get 302-redirected to the book host so members visiting
# /account/ end up on the public class site (where /account/ actually lives).
# /p/ is a piece's public page (#1484): its QR label may be scanned with either host in mind.
# /shop/ is the shop pages (#1609), which live beside it.
PUBLIC_ONLY_PATH_PREFIXES: tuple[str, ...] = ("/account/", "/p/", "/shop/")

# Retired guilds host (#1616). Guild pages are members only, so every request to a host
# here, any method, 301s to the same path and query on MEMBER_BASE_URL: an old Discord or
# email link lands on sign in on the members host. Auto-added to ALLOWED_HOSTS so it keeps
# answering until its DNS record and Render custom domain are removed.
GUILDS_HOSTS = [
    h.strip().lower() for h in os.environ.get("GUILDS_HOSTS", "guilds.pastlives.space").split(",") if h.strip()
]
ALLOWED_HOSTS += [h for h in GUILDS_HOSTS if h not in ALLOWED_HOSTS]
# Vanity calendar alias. Every request to a host listed here 302s to the community
# calendar on the members domain (calendar.pastlives.space — printed on flyers etc.).
# Hosts are auto-added to ALLOWED_HOSTS so go-live needs only DNS + the Render domain.
CALENDAR_REDIRECT_HOSTS = [
    h.strip().lower()
    for h in os.environ.get("CALENDAR_REDIRECT_HOSTS", "calendar.pastlives.space").split(",")
    if h.strip()
]
ALLOWED_HOSTS += [h for h in CALENDAR_REDIRECT_HOSTS if h not in ALLOWED_HOSTS]
# Signage surface. SIGNAGE_HOSTS is the set of hostnames that serve the unattended
# full-screen digital-signage slideshow (slideshow.pastlives.space). Root redirects
# to the first enabled zone's player and only the read-only kiosk views below resolve
# there; everything else 404s. Empty defaults are safe hooks — until DNS +
# DJANGO_ALLOWED_HOSTS include the host, no request ever reaches the signage branch.
# Go-live: set SIGNAGE_HOSTS=slideshow.pastlives.space and add the host to
# ALLOWED_HOSTS. Do NOT add it to PUBLIC_HOSTS or GUILDS_HOSTS, and no
# CSRF_TRUSTED_ORIGINS entry is needed (the player is read-only — it never POSTs).
SIGNAGE_HOSTS = [
    h.strip().lower() for h in os.environ.get("SIGNAGE_HOSTS", "slideshow.pastlives.space").split(",") if h.strip()
]
# Absolute base URL of the signage surface, used to build the set-and-forget per-zone
# player URL and the QR staff scan to point a monitor at a screen.
SIGNAGE_BASE_URL = os.environ.get("SIGNAGE_BASE_URL", "https://slideshow.pastlives.space").rstrip("/")
# Precise allowlist of view names that may resolve on the signage host — just the
# read-only player and its poll target. There is no login on this surface.
SIGNAGE_ALLOWED_VIEW_NAMES: frozenset[str] = frozenset({"signage_player", "signage_deck"})

# Tours surface (#948). TOURS_HOSTS serve the public facility tour booking page
# (tours.pastlives.space): the root is the booking page, and only the views below (plus
# allauth's ``account_*`` sign in views, so a visitor can sign in to have their name and
# email filled in) resolve there; everything else 404s, and the tour views 404 on every
# other host. Hosts are auto-added to ALLOWED_HOSTS and, over https, CSRF_TRUSTED_ORIGINS,
# so go-live needs only DNS and the Render custom domain. Do NOT add a tours host to
# PUBLIC_HOSTS or GUILDS_HOSTS.
TOURS_HOSTS = [
    h.strip().lower() for h in os.environ.get("TOURS_HOSTS", "tours.pastlives.space").split(",") if h.strip()
]
ALLOWED_HOSTS += [h for h in TOURS_HOSTS if h not in ALLOWED_HOSTS]
CSRF_TRUSTED_ORIGINS += [f"https://{h}" for h in TOURS_HOSTS if f"https://{h}" not in CSRF_TRUSTED_ORIGINS]
# Absolute base URL of the tours surface: the visitor emails' Reschedule and Cancel links.
TOURS_BASE_URL = os.environ.get("TOURS_BASE_URL", "https://tours.pastlives.space").rstrip("/")
TOURS_ALLOWED_VIEW_NAMES: frozenset[str] = frozenset(
    {
        "tours_public:book",
        "tours_public:booked",
        "tours_public:manage",
        "tours_public:reschedule",
        "tours_public:cancel",
        # The front desk kiosk (#950): each view also needs the kiosk cookie.
        "tours_kiosk:home",
        "tours_kiosk:check_in",
        "tours_kiosk:check_in_result",
        "tours_kiosk:book",
        "tours_kiosk:booked",
        "tours_kiosk:walk_in",  # Walk In (#1451)
        # This host's robots.txt and sitemap (#1259).
        "robots_txt",
        "sitemap_xml",
        # The changelog's entries, which a page's version badge loads on first open (#1436).
        "changelog_pages",
    }
)

# Allauth needs to know about the reverse proxy to resolve client IPs for rate limiting
ALLAUTH_TRUSTED_PROXY_COUNT = int(os.environ.get("ALLAUTH_TRUSTED_PROXY_COUNT", "0"))

INSTALLED_APPS = [
    "unfold",
    "unfold.contrib.forms",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    # One /sitemap.xml per host (#1259, core.sitemaps).
    "django.contrib.sitemaps",
    # Lets project templates override Django's built-in form widget templates
    # (see FORM_RENDERER below and templates/django/forms/widgets/).
    "django.forms",
    # Third-party
    "allauth",
    "allauth.account",
    "anymail",
    # The durable task queue's tables and admin (TASKS below, core/tasks.py). Listed before
    # core so core/admin.py can re-register its admin in the unfold theme.
    "django_tasks_db",
    # Project apps
    "core",
    "hub",
    "classes",
    "membership",
    "billing",
    "airtable_sync",
    "kiln",
    "polls",
    "hq",
    "tours",
    "social",
    # Pieces members sell from a shelf by their QR code (#1484).
    "sell",
    # One set of hours per person for every kind they give (#1300).
    "hours",
    # REST API
    "rest_framework",
    "rest_framework.authtoken",
    # The OpenAPI schema and docs page at /api/v1/schema/ and /api/v1/docs/ (#1791).
    "drf_spectacular",
    # Swagger UI's files, served from our own static path instead of a CDN (#1791).
    "drf_spectacular_sidecar",
    # OpenID Connect provider — this app is the identity for the Knowledge Base (see
    # OAUTH2_PROVIDER below). Installing it adds the tables; it grants nothing until a client
    # application row exists, and the KB is the only one there is.
    "oauth2_provider",
]

# django-extensions (shell_plus and friends) is a local-dev tool in requirements-dev.txt only.
# Production installs requirements.txt, so the app is added only where it is installed (#1434).
if importlib.util.find_spec("django_extensions") is not None:
    INSTALLED_APPS.append("django_extensions")

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.TokenAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 50,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

# Whose API token also works on every portal page and button (#1899, core/portal_token.py): user ids,
# separated by commas. Each must be an admin at the time of the call too. Blank means nobody. It lives in
# the environment, not in Site Settings, so no admin and no leaked token can widen it. Anything but
# numbers refuses to boot.
PORTAL_TOKEN_USER_IDS: frozenset[int] = frozenset(
    int(user_id) for user_id in os.environ.get("PORTAL_TOKEN_USER_IDS", "").split(",") if user_id.strip()
)

#: The guide to building a frontend on the API, linked from the docs page (#1791).
API_GUIDE_URL = "https://github.com/Past-Lives-Makerspace/plfog/blob/main/docs/api/README.md"

# The schema at /api/v1/schema/ and its page at /api/v1/docs/ are public and describe shapes
# only: no row is read to build them. Swagger UI comes from drf-spectacular-sidecar, pinned and
# served from our own static files, so no third party script runs on the portal's origin, and its
# Try it out sends GET only, so the public page cannot fire a write (#1791).
SPECTACULAR_SETTINGS = {
    "TITLE": "Past Lives Member Portal API",
    "DESCRIPTION": (
        "The REST API of the Past Lives Makerspace member portal. Every operation names its auth: "
        "none, any member's token, or an admin token. Send a token as `Authorization: Token <key>`. "
        "Lists are paged 50 at a time with `?page=`.\n\n"
        f"Building a frontend? Start with the [API guide]({API_GUIDE_URL})."
    ),
    "VERSION": "v1",
    "EXTERNAL_DOCS": {"description": "API guide", "url": API_GUIDE_URL},
    "SERVE_PERMISSIONS": ["rest_framework.permissions.AllowAny"],
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "SWAGGER_UI_SETTINGS": {"supportedSubmitMethods": ["get"]},
    # Several models call a choice set ``Status``; each gets its own name in the schema.
    "ENUM_NAME_OVERRIDES": {
        "MemberStatusEnum": "membership.models.Member.Status",
        "WikiPageStatusEnum": "membership.models.WikiPage.Status",
        "EventSyncStateEnum": "membership.models.CommunityEvent.SyncState",
        "FeedbackStatusEnum": "core.models.FeedbackRequest.Status",
        "WikiPageKindEnum": "membership.models.WikiPage.Kind",
        "WikiPageWritableKindEnum": "hub.forms.WIKI_WRITABLE_KIND_CHOICES",
        "ClassOfferingStatusEnum": "classes.models.ClassOffering.Status",
    },
}

MIDDLEWARE = [
    # First: every other middleware, the view and the template read SiteConfiguration once per request (#1436).
    "core.middleware.SiteConfigurationScopeMiddleware",
    # Remembers the request, so an error alert from a caught logger.error names its method and path (#1693).
    "core.error_alerts.ErrorAlertRequestMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    # A named admin's API token on a portal page (#1899). Directly inside the session, so the surface, CSRF, sign
    # in, lockout and agreement below all see the token's person, and the answer to a token never saves a session.
    "core.portal_token.PortalTokenMiddleware",
    "django.middleware.common.CommonMiddleware",
    "core.middleware.SurfaceMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # A visit keeps a login alive for another 90 days, written at most once a day (#1845).
    "core.login_sessions.LoginSessionMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    # Remembers where a visitor to the class pages came from, for their registration (core.visit_source).
    "core.visit_source.VisitSourceMiddleware",
    "core.middleware.ToastFlashMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "hub.view_as.ViewAsMiddleware",
    # Before the lockout and the agreement: Set your password comes before any other page (#1659).
    "plfog.password_sign_in.PasswordChoiceMiddleware",
    "core.middleware.MemberLockoutMiddleware",
    "core.middleware.MemberAgreementMiddleware",
    # After the lockout: an event, calendar or Help page on the classes host 301s to the members host (#1259).
    "core.middleware.CanonicalHostMiddleware",
    # A feature in the Admins and chosen people state closes its own pages to everyone else (#1815).
    "hub.feature_gate.FeatureGateMiddleware",
    "plfog.service_worker_middleware.ServiceWorkerAllowedMiddleware",
    # Last, so it sees the final response: one usage row per signed in page view (#1078).
    "core.middleware.PageViewMiddleware",
]

ROOT_URLCONF = "plfog.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.registration_mode",
                "core.context_processors.app_version",
                "core.context_processors.makerspace_wiki",
                "core.context_processors.knowledge_base",
                "core.context_processors.theme",
                "core.context_processors.feature_flags",
                "core.context_processors.brand",
                "core.context_processors.google_analytics",
                "core.context_processors.meta_pixel",
                "core.context_processors.surface",
                "core.context_processors.environment",
                "core.context_processors.persona",
                "billing.context_processors.tab_context",
                "hub.context_processors.hub_sidebar",
                "hub.context_processors.staff_onboarding",
                "core.context_processors.notification_badge",
                "core.context_processors.tour_runtime",
                "core.context_processors.guidance_show",
            ],
        },
    },
]

WSGI_APPLICATION = "plfog.wsgi.application"

# Database
DATABASE_URL = os.environ.get("DATABASE_URL")
_IS_PYTEST = "pytest" in sys.argv[0] or "PYTEST_CURRENT_TEST" in os.environ

if DATABASE_URL:
    DATABASES = {"default": dj_database_url.parse(DATABASE_URL)}
elif _IS_PYTEST:
    # Tests run without docker by default — use local sqlite file.
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": str(BASE_DIR / "db.sqlite3"),
        }
    }
else:
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured(
        "DATABASE_URL is not set. Start the dev server with `make server` "
        "(loads .env automatically) or export DATABASE_URL yourself. "
        "Refusing to fall back to on-disk sqlite — it causes schema drift "
        "between local dev and prod."
    )

# Cache — must be shared across gunicorn workers for allauth's rate limits
# (and our login-abuse circuit breaker) to actually hold. Defaults to the same
# Postgres database in any deployment that has DATABASE_URL set; falls back to
# in-process LocMemCache for tests so suites don't need a separate table.
if _IS_PYTEST:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "plfog-test-cache",
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": "plfog_cache_table",
        }
    }

# Durable task queue (django.tasks, core/tasks.py, docs/adr/0003-durable-task-queue.md).
# Everywhere but pytest, an enqueued task is a row in Postgres that the separate
# `python manage.py db_worker` process runs, so a redeploy of the web service never loses it;
# local dev included, so run the worker beside the dev server (`make worker`) or tasks wait.
# Under pytest the immediate backend runs a task at enqueue time, with no worker and no rows.
if _IS_PYTEST:
    TASKS = {"default": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"}}
else:
    TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "America/Los_Angeles"
USE_I18N = True
USE_TZ = True

# Static files
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

# Media (user uploads). Stored on Cloudflare R2 in any environment that has the
# R2 env vars configured; otherwise falls back to local FileSystemStorage so
# tests and unconfigured dev machines keep working without external dependencies.
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

R2_ACCOUNT_ID = os.environ.get("R2_ACCOUNT_ID", "")
R2_BUCKET_NAME = os.environ.get("R2_BUCKET_NAME", "")
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_PUBLIC_URL = os.environ.get("R2_PUBLIC_URL", "").rstrip("/")
_R2_READY = all([R2_ACCOUNT_ID, R2_BUCKET_NAME, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_PUBLIC_URL])
# The Social tab's files (#1457) live in their own PRIVATE bucket on the same R2 account: the media
# bucket above is served publicly, and the social archive is for members with clearance only. Read
# through short-lived signed URLs, never a public one. Blank keeps the Social uploads dark.
SOCIAL_R2_BUCKET_NAME = os.environ.get("SOCIAL_R2_BUCKET_NAME", "")
# Local development only: an S3-compatible server to stand in for R2 (e.g. moto_server at
# http://127.0.0.1:9000), so Submit Content can be tried end to end on a laptop. Blank is real R2.
SOCIAL_R2_ENDPOINT_URL = os.environ.get("SOCIAL_R2_ENDPOINT_URL", "")
# Scheduled posts publish themselves to @pastlivesmakerspace (#1545, social.meta): a Meta system user
# token with instagram_content_publish, and the Instagram account's user id. Either blank turns auto
# posting off, and the Content Calendar says so. The token is a secret: never log it.
META_SYSTEM_USER_TOKEN = os.environ.get("META_SYSTEM_USER_TOKEN", "")
META_IG_USER_ID = os.environ.get("META_IG_USER_ID", "")

# The guild whose kiln the kiln tickets serve (#691): its staff are the kiln crew. Production's
# Ceramics Guild carries this slug; an environment variable points a preview at another guild.
KILN_GUILD_SLUG = os.environ.get("KILN_GUILD_SLUG", "ceramics-guild")

# Maximum upload size for ImageField uploads (members, guilds, classes).
MAX_UPLOAD_IMAGE_BYTES = int(os.environ.get("MAX_UPLOAD_IMAGE_BYTES", str(10 * 1024 * 1024)))  # 10 MB

# Maximum upload size for document FileField uploads (guild meeting-note attachments).
MAX_UPLOAD_DOCUMENT_BYTES = int(os.environ.get("MAX_UPLOAD_DOCUMENT_BYTES", str(25 * 1024 * 1024)))  # 25 MB

# Auto-resize ceilings (longest edge in pixels) applied by core.images.normalize_image
# on save. Hero/banner images get a higher cap; gallery/profile images sit lower.
IMAGE_MAX_LONG_EDGE_HERO = int(os.environ.get("IMAGE_MAX_LONG_EDGE_HERO", "2400"))
IMAGE_MAX_LONG_EDGE_GALLERY = int(os.environ.get("IMAGE_MAX_LONG_EDGE_GALLERY", "1600"))
IMAGE_MAX_LONG_EDGE_PROFILE = int(os.environ.get("IMAGE_MAX_LONG_EDGE_PROFILE", "1200"))

# Mailchimp — newsletter/marketing subscribes. Fallback only: the SiteConfiguration
# singleton wins when an admin has pasted credentials into Site Settings. These exist so
# a deployment can enable Mailchimp without an account-scoped key sitting in the database
# in plaintext. Blank on both sides disables the integration entirely.
MAILCHIMP_API_KEY = os.environ.get("MAILCHIMP_API_KEY", "")
MAILCHIMP_LIST_ID = os.environ.get("MAILCHIMP_LIST_ID", "")


# Google Calendar push (FOG → Google). The service-account JSON key (raw JSON or its
# base64 encoding) is the credential; the flag is the infrastructure master switch that
# says "credentials are present and loadable." Both are blank/off by default so the app
# and tests run without real credentials (the "disabled when blank" idiom). A second,
# admin-facing runtime toggle lives on SiteConfiguration.google_calendar_sync_enabled —
# the push service acts only when BOTH are on and a target Calendar ID is set.
GOOGLE_SERVICE_ACCOUNT_JSON = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "")
GOOGLE_CALENDAR_SYNC_ENABLED = os.environ.get("GOOGLE_CALENDAR_SYNC_ENABLED", "").lower() == "true"

# The Meta Pixel on the public class site (classes.pastlives.space), measuring PLM's Meta ads.
# Blank leaves it off everywhere, so dev and tests never load Meta's script. Production sets the
# pixel of PLM's Meta business, the one www.pastlives.space already runs.
META_PIXEL_ID = os.environ.get("META_PIXEL_ID", "").strip()

# Tour Guides connect their own Google Calendar (#951): a Google Cloud OAuth client of type "Web
# application" whose authorized redirect URI is MEMBER_BASE_URL + /facility-tours/google/callback/.
# Either blank leaves the feature dormant (the My Hours tab says so).
# The tokens it stores are encrypted with STRIPE_FIELD_ENCRYPTION_KEY.
GOOGLE_OAUTH_CLIENT_ID = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
GOOGLE_OAUTH_CLIENT_SECRET = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()

# Eventbrite listing push for classes (#652). A private token from the Past Lives Eventbrite
# account, the organization the events are created under, and the venue every class meets at.
# Blank by default so the app and tests run without them; any blank one (the organizer below too)
# disables the push, as does the admin toggle SiteConfiguration.eventbrite_sync_enabled.
EVENTBRITE_PRIVATE_TOKEN = os.environ.get("EVENTBRITE_PRIVATE_TOKEN", "").strip()
EVENTBRITE_ORGANIZATION_ID = os.environ.get("EVENTBRITE_ORGANIZATION_ID", "").strip()
EVENTBRITE_VENUE_ID = os.environ.get("EVENTBRITE_VENUE_ID", "").strip()
# The Past Lives organizer profile every event is created and updated under (#720). Blank turns
# the push off, like a missing token.
EVENTBRITE_ORGANIZER_ID = os.environ.get("EVENTBRITE_ORGANIZER_ID", "").strip()
# The secret path segment of the inbound order webhook (/billing/webhooks/eventbrite/<secret>/).
# Eventbrite signs nothing, so this keeps strangers from making plfog spend its API allowance;
# blank turns the webhook off (every delivery is a 404).
EVENTBRITE_WEBHOOK_SECRET = os.environ.get("EVENTBRITE_WEBHOOK_SECRET", "").strip()

# Member invites — how long (in days) an un-accepted invite stays "Pending" before the
# Manage Members panel shows it as "Expired". Advisory only: the signup link keeps
# working; resending an invite resets the clock (see Invite.is_expired / send_invite_email).
INVITE_EXPIRY_DAYS = int(os.environ.get("INVITE_EXPIRY_DAYS", "14"))

# Discord — per-event broadcast channel for the notification spine (design §2.4,
# Decision 9). The global webhook is the default target for every event; per-event
# routing overrides are configured in the admin area (Phase 3). The DiscordChannel
# adapter is a no-op (disabled) when this is blank, mirroring how the other
# integrations stay dark without credentials.
DISCORD_NOTIFY_WEBHOOK_URL = os.environ.get("DISCORD_NOTIFY_WEBHOOK_URL", "").strip()

# Discord bot + OAuth credentials for the per-member Discord DM channel. The bot
# ("Past Lives Bot") DMs a member who has linked their Discord account; OAuth (identify
# scope) is how a member links it. Each is blank by default so the app and tests run
# without real credentials — a blank bot token makes the DM channel a no-op and blank
# client credentials disable the account-linking flow (the "disabled when blank" idiom).
DISCORD_BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
DISCORD_CLIENT_ID = os.environ.get("DISCORD_CLIENT_ID", "").strip()
DISCORD_CLIENT_SECRET = os.environ.get("DISCORD_CLIENT_SECRET", "").strip()

# Discord Interactions endpoint public key (ed25519). Every inbound interaction
# Discord sends to /discord/interactions/ is signed; this key verifies it. Blank by
# default so the app and tests run without it — and a blank key FAILS CLOSED (every
# signature check returns False, so an unconfigured endpoint rejects everything with
# a 401 rather than trusting an unsigned body). Copy it from the Discord Developer
# Portal → your application → General Information → Public Key.
DISCORD_INTERACTIONS_PUBLIC_KEY = os.environ.get("DISCORD_INTERACTIONS_PUBLIC_KEY", "").strip()

if _R2_READY:
    _default_storage = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": R2_BUCKET_NAME,
            "access_key": R2_ACCESS_KEY_ID,
            "secret_key": R2_SECRET_ACCESS_KEY,
            "endpoint_url": f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
            "region_name": "auto",
            "signature_version": "s3v4",
            "addressing_style": "virtual",
            # R2 does not support per-object ACLs; the bucket's Public Development URL
            # (or a custom domain) serves files publicly.
            "default_acl": None,
            "querystring_auth": False,
            "custom_domain": R2_PUBLIC_URL.replace("https://", "").replace("http://", ""),
            "url_protocol": "https:",
            "file_overwrite": False,
        },
    }
else:
    _default_storage = {"BACKEND": "django.core.files.storage.FileSystemStorage"}

STORAGES = {
    "default": _default_storage,
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Use the regular template engine for form widgets so we can override Django's
# built-in widget templates from templates/django/forms/widgets/. See
# templates/django/forms/widgets/clearable_file_input.html for the customized
# image/file upload UI used by every ImageField/FileField (admin + hub).
FORM_RENDERER = "django.forms.renderers.TemplatesSetting"

# Django WebPush settings - MUST be configured via environment variables
# In CI (CI=true), use placeholder values that will fail at push time, not at startup
if os.environ.get("CI"):  # pragma: no cover -- settings.py loads before coverage
    # CI environments: use placeholders that will fail when actually sending push
    WEBPUSH_SETTINGS = {
        "VAPID_PUBLIC_KEY": "BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LF",
        "VAPID_PRIVATE_KEY": "UUxI4O8-FbRouAf7-7OT9l1E3_5N9K1L2B3",
        "VAPID_ADMIN_EMAIL": "ci@test.example.com",
    }
else:
    # Production/build: use .get() so collectstatic succeeds at Docker build time.
    # A Django system check (core.E001) errors if these are empty on `manage.py check --deploy`.
    WEBPUSH_SETTINGS = {
        "VAPID_PUBLIC_KEY": os.environ.get("WEBPUSH_VAPID_PUBLIC_KEY", ""),
        "VAPID_PRIVATE_KEY": os.environ.get("WEBPUSH_VAPID_PRIVATE_KEY", ""),
        "VAPID_ADMIN_EMAIL": os.environ.get("WEBPUSH_VAPID_ADMIN_EMAIL", ""),
    }

# Firebase Cloud Messaging (native app push). Raw service-account JSON for the
# firebase-adminsdk service account. Blank in dev/CI → core.fcm.send_fcm is a no-op.
FCM_SERVICE_ACCOUNT_JSON = os.environ.get("FCM_SERVICE_ACCOUNT_JSON", "")

# Android App Links (#1242): the SHA-256 fingerprints of the certificates that sign the Play
# build, comma separated, as Play Console shows them under Test and release > App integrity >
# App signing key certificate. Served in /.well-known/assetlinks.json (core.app_links). Blank
# serves an empty list, so links keep opening in the browser.
ANDROID_APP_LINK_SHA256 = os.environ.get("ANDROID_APP_LINK_SHA256", "")

# Django Sites
SITE_ID = 1

# Authentication
# allauth's email backend, refusing a password unless password sign in is on for that account,
# by the member (#1844) or an admin (#1659, plfog/password_sign_in.py). ModelBackend serves username sign in, which no
# page offers (/admin/login/ is replaced); the test suite's client.login uses it.
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "plfog.password_sign_in.PasswordSignInBackend",
]

# Allauth (v65+ format)
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*"]
ACCOUNT_EMAIL_VERIFICATION = "none"
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_SESSION_REMEMBER = True

LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/"

ACCOUNT_ADAPTER = "plfog.adapters.AdminRedirectAccountAdapter"

ACCOUNT_EMAIL_SUBJECT_PREFIX = ""
ACCOUNT_FORMS = {
    # Log in with password (#1659); the backend refuses accounts without password sign in on.
    "login": "plfog.password_sign_in.PasswordLoginForm",
    "signup": "plfog.adapters.MarketingOptInSignupForm",
    "request_login_code": "plfog.adapters.AutoCreateUserLoginCodeForm",
    "confirm_login_code": "plfog.adapters.GoldenTicketConfirmLoginCodeForm",
}

# Login-by-code (passwordless email login)
ACCOUNT_LOGIN_BY_CODE_ENABLED = True
ACCOUNT_LOGIN_BY_CODE_TIMEOUT = 300  # 5 minutes
ACCOUNT_LOGIN_BY_CODE_MAX_ATTEMPTS = 5

# Anti-abuse: random-email submissions to /accounts/login/code/ used to trigger
# an "unknown account" email per attempt, which is what burned through our
# Resend daily quota. Silently dropping these emails preserves the standard
# enumeration-prevention UX (the form still reports "we sent you a code") while
# eliminating the spam vector entirely.
ACCOUNT_EMAIL_UNKNOWN_ACCOUNTS = False

# Tighten allauth's built-in per-IP/per-key rate limits for login-code requests.
# Defaults are 20/m/ip,3/m/key which is too generous for a transactional mail budget.
# History worth keeping: this comment used to claim a 3,000/day Resend ceiling, and on
# 2026-09-03 a results send to the full membership was rejected with HTTP 429 "You have
# reached your daily email sending quota" after roughly 224 messages — fewer than one
# per active member. The account moved to Resend Pro in September 2026: no daily cap,
# 50,000/month, which is ample headroom for an all-member send at current size. The rate
# limits below are kept anyway, because they exist to stop login-code abuse rather than
# to ration quota. If a send is ever rejected again, the recovery path is
# core.events.emit._release_delivery, which hands the slot back so a retry reaches only
# the members who were missed.
# These keys merge into allauth.account.app_settings defaults.
# Rate limiting only gets in the way during local development — repeated
# login/test cycles trip allauth's "Too many failed login attempts" guard.
# allauth treats RATE_LIMITS=False as "disable everything", so turn it off
# entirely when DEBUG is on, and keep the real limits in production.
# The per-key cap is 10/h, not 3/h: 3 was tight enough that a live demo or a
# support session walking a member through login burned the hour's budget in
# under a minute, and the resulting error is indistinguishable from the
# honeypot's. The global circuit breaker below is the real quota backstop.
ACCOUNT_RATE_LIMITS: dict[str, str] | bool = False if DEBUG else {"request_login_code": "5/m/ip,10/h/key"}

# Global circuit breaker on outgoing login-code emails. Hard backstop in case
# the per-IP/per-key limits are bypassed (e.g. distributed attack). Hourly cap
# protects against bursts; daily cap protects against slow drip. Both are
# best-effort counters in the shared cache.
LOGIN_CODE_HOURLY_LIMIT = int(os.environ.get("LOGIN_CODE_HOURLY_LIMIT", "100"))
LOGIN_CODE_DAILY_LIMIT = int(os.environ.get("LOGIN_CODE_DAILY_LIMIT", "500"))

EMAIL_BACKEND = os.environ.get(
    "EMAIL_BACKEND",
    "django.core.mail.backends.console.EmailBackend" if DEBUG else "anymail.backends.resend.EmailBackend",
)
# SMTP target for the local Mailpit catcher (only used when EMAIL_BACKEND is the SMTP backend).
EMAIL_HOST = os.environ.get("EMAIL_HOST", "localhost")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "1025"))

ANYMAIL = {
    "RESEND_API_KEY": os.environ.get("RESEND_API_KEY"),
}

DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "noreply@pastlives.space")

# Base URL for the public class site, used to build absolute links in emails and Discord posts.
BOOK_BASE_URL = os.environ.get("BOOK_BASE_URL", "https://classes.pastlives.space")

# Admins to notify on new class registrations (comma-delimited emails). Empty = no admin notifications.
CLASS_ADMIN_NOTIFY_EMAILS = os.environ.get("CLASS_ADMIN_NOTIFY_EMAILS", "")

# Airtable sync — bidirectional sync between Django and Airtable
AIRTABLE_API_TOKEN = os.environ.get("AIRTABLE_API_TOKEN", "")
AIRTABLE_BASE_ID = os.environ.get("AIRTABLE_BASE_ID", "")
AIRTABLE_SYNC_ENABLED = os.environ.get("AIRTABLE_SYNC_ENABLED", "false").lower() == "true"

# Stripe — billing integration
# All Stripe API credentials live in the BillingSettings DB row, configured via
# the admin Payments dashboard → Settings tab. The only env var required is the
# Fernet encryption key that protects secrets at rest.
# Generate one with:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Losing this key bricks all stored Stripe credentials.
STRIPE_FIELD_ENCRYPTION_KEY = os.environ.get("STRIPE_FIELD_ENCRYPTION_KEY", "")

# Logging — ensure tracebacks reach stderr (captured by Render/Gunicorn)
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
        },
        # Posts ERROR records to the leadership errors channel (#1693); off while the URL is blank.
        "error_alerts": {
            "class": "core.error_alerts.ErrorAlertHandler",
            "level": "ERROR",
        },
    },
    "root": {
        "handlers": ["console", "error_alerts"],
        "level": "WARNING",
    },
    "loggers": {
        "django": {
            "handlers": ["console", "error_alerts"],
            "level": "INFO" if DEBUG else "WARNING",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["console", "error_alerts"],
            "level": "ERROR",
            "propagate": False,
        },
        "airtable_sync": {
            "handlers": ["console", "error_alerts"],
            "level": "INFO" if DEBUG else "WARNING",
            "propagate": False,
        },
    },
}

# django-unfold admin theme
UNFOLD = {
    "SITE_TITLE": "FOG Admin",
    "SITE_HEADER": "FOG Admin",
    "SITE_SYMBOL": "camping",
    "SITE_FAVICONS": [
        {
            "rel": "icon",
            "sizes": "100x100",
            "type": "image/png",
            "href": lambda request: static("img/favicon.png"),
        },
    ],
    "SITE_LOGO": {
        "light": lambda request: static("img/favicon.png"),
        "dark": lambda request: static("img/favicon.png"),
    },
    "DASHBOARD_CALLBACK": "plfog.dashboard.dashboard_callback",
    "SHOW_HISTORY": True,
    "SHOW_VIEW_ON_SITE": True,
    "THEME": "dark",
    "BORDER_RADIUS": "6px",
    "COLORS": {
        "base": {
            # Matched to hub hex colors:
            #   950 = #12121f (main bg)
            #   900 = #1a1a2e (topbar/panels)
            #   700 = #092E4C (sidebar/cards)
            "50": "oklch(95% 0.01 250)",
            "100": "oklch(90% 0.02 250)",
            "200": "oklch(80% 0.03 250)",
            "300": "oklch(65% 0.04 245)",
            "400": "oklch(50% 0.05 245)",
            "500": "oklch(40% 0.05 245)",
            "600": "oklch(33% 0.05 242)",
            "700": "oklch(25.5% 0.055 240)",
            "800": "oklch(20% 0.035 265)",
            "900": "oklch(17% 0.025 265)",
            "950": "oklch(13.5% 0.025 265)",
        },
        "primary": {
            # Tuscan Yellow #EEB44B
            "50": "oklch(97% 0.03 80)",
            "100": "oklch(94% 0.06 80)",
            "200": "oklch(90% 0.10 80)",
            "300": "oklch(85% 0.13 78)",
            "400": "oklch(82% 0.145 77)",
            "500": "oklch(80% 0.145 76)",
            "600": "oklch(72% 0.13 76)",
            "700": "oklch(60% 0.12 76)",
            "800": "oklch(48% 0.10 76)",
            "900": "oklch(38% 0.08 76)",
            "950": "oklch(28% 0.05 76)",
        },
        "font": {
            # Cream #F4EFDD / Muted #96ACBB
            "subtle-light": "oklch(72% 0.025 225)",
            "subtle-dark": "oklch(72% 0.025 225)",
            "default-light": "oklch(92% 0.015 95)",
            "default-dark": "oklch(92% 0.015 95)",
            "important-light": "oklch(95% 0.02 95)",
            "important-dark": "oklch(95% 0.02 95)",
        },
    },
    "LOGIN": {
        "image": lambda request: static("img/favicon.png"),
    },
    "STYLES": [
        lambda request: static("css/unfold-custom.css"),
    ],
    "SIDEBAR": {
        "show_search": False,
        "show_all_applications": False,
        "navigation": [
            {
                "items": [
                    {
                        "title": "Manage Classes",
                        "icon": "school",
                        "link": reverse_lazy("classes:admin_classes"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": "Members",
                        "icon": "group",
                        "link": reverse_lazy("admin:membership_member_changelist"),
                    },
                    {
                        "title": "Site Settings",
                        "icon": "settings",
                        "link": reverse_lazy("admin:core_siteconfiguration_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": "Background Tasks",
                        "icon": "pending_actions",
                        "link": reverse_lazy("admin:django_tasks_database_dbtaskresult_changelist"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": "Voting Dashboard",
                        "icon": "how_to_vote",
                        "link": reverse_lazy("admin:index"),
                    },
                ],
            },
            {
                "title": "Billing",
                "items": [
                    {
                        "title": "Payments",
                        "icon": "payments",
                        "link": reverse_lazy("billing_admin_dashboard"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                    {
                        "title": "Reports",
                        "icon": "assessment",
                        "link": reverse_lazy("billing_admin_reports"),
                        "permission": lambda request: request.user.is_superuser,
                    },
                ],
            },
        ],
    },
}


# --- OpenID Connect provider ------------------------------------------------------------------
# This app is the identity for the Knowledge Base: a member clicks Knowledge Base in the sidebar,
# the KB sends them here, and they arrive there already signed in as whoever they are here. The KB
# keeps its own accounts but stops authoring them — it reads `fog_role` off the ID token and maps
# it to one of its access tiers on every login, so a role changed here is a tier changed there on
# the member's next visit and nobody administers a second account.
#
# Nothing is granted by installing this. `oauth2_provider` adds tables; authorisation requires an
# Application row naming a client id, a secret and an exact redirect URI, and the KB is the only
# one that exists. Without `OIDC_RSA_PRIVATE_KEY` the OIDC endpoints refuse to issue anything at
# all, which is the state of every environment that has not deliberately been given a key.
OIDC_RSA_PRIVATE_KEY = os.environ.get("OIDC_RSA_PRIVATE_KEY", "")

OAUTH2_PROVIDER = {
    "OIDC_ENABLED": bool(OIDC_RSA_PRIVATE_KEY),
    "OIDC_RSA_PRIVATE_KEY": OIDC_RSA_PRIVATE_KEY,
    # `openid` is required by the protocol. `profile` and `email` are the standard claims; `roles`
    # is ours and is what carries `fog_role`. A scope the client did not ask for is not emitted,
    # so the KB has to request `roles` deliberately to learn anything about authority.
    "SCOPES": {
        "openid": "Confirm who you are",
        "profile": "Your name",
        "email": "Your email address",
        "roles": "Your role at Past Lives Makerspace",
    },
    "OAUTH2_VALIDATOR_CLASS": "core.oidc.FogOAuth2Validator",
    # Short-lived, because the KB re-reads the member's role on every login and a stale token is a
    # stale role. The authorization-code grant does issue a refresh token, so it is rotated on use:
    # a replayed one is then a used one, and the window for a leaked token is a single exchange.
    "ACCESS_TOKEN_EXPIRE_SECONDS": 3600,
    "ROTATE_REFRESH_TOKEN": True,
    "PKCE_REQUIRED": True,
}
