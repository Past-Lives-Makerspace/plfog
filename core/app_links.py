"""Android App Links and iOS Universal Links for the member portal (#1242).

With the app installed, tapping a member portal link (an email, a chat message, a flyer QR code)
opens that page inside the app instead of the browser. The phone decides that by fetching two
files from this site, served by ``core.views.assetlinks_json`` and
``core.views.apple_app_site_association``:

- ``/.well-known/assetlinks.json`` names the Android package and the SHA-256 fingerprints of the
  certificates allowed to sign it. Play re-signs every release with the Play App Signing key, so
  that fingerprint comes from the Play Console and reaches us through the
  ``ANDROID_APP_LINK_SHA256`` environment variable. Blank, the file is an empty list and no link
  opens the app, which is safe; a wrong fingerprint would also open nothing, but silently.
- ``/.well-known/apple-app-site-association`` names the iOS app and which paths it takes.

Some paths must finish in the browser that started them: sign in and OAuth callbacks (the browser
holds the state cookie or the session that started the flow) and the Stripe Checkout returns (the
member paid in that browser). ``EXCLUDED_PATHS`` lists them. iOS enforces the list from the
association file itself. Android's intent filter cannot exclude paths below API 35, so the app's
``MainActivity`` carries the same list and hands an excluded link back to the browser; a spec
keeps the two copies equal.
"""

import fnmatch
import logging
import re
from typing import Any

from django.conf import settings

logger = logging.getLogger(__name__)

ANDROID_PACKAGE = "app.pastlives.hub"
# Team id (DEVELOPMENT_TEAM in mobile/ios/App/App.xcodeproj) plus the bundle id.
IOS_APP_ID = "75P94ZF85M.app.pastlives.hub"

# Glob patterns over the URL path: "*" matches any run of characters, slashes included, the way
# both Apple's association file and MainActivity read them. Keep MainActivity.EXCLUDED_PATHS equal.
EXCLUDED_PATHS: tuple[str, ...] = (
    # Sign in: login codes, social account callbacks, biometric unlock, locked out notice.
    "/accounts/*",
    # Cross host session relay between the member and class sites.
    "/auth/relay/*",
    # OpenID Connect provider the Knowledge Base signs members in through.
    "/o/*",
    # Discord connect and its OAuth callbacks, and the signed interactions endpoint.
    "/settings/discord/*",
    "/discord/*",
    # Google Calendar connect and callback for tour hosts.
    "/facility-tours/google/*",
    # Stripe: webhooks, the Connect onboarding return, and every Checkout success or cancel return.
    "/billing/webhooks/*",
    "/billing/payouts/*",
    "/cubbies/checkout/*",
    "/orientation/checkout/*",
    "/orientation/bills/return/*",
    "/orientation/bills/cancelled/*",
    "/late-fees/return/*",
    "/late-fees/cancelled/*",
    "/equipment/*/checkout/*",
    "/classes/*/register/*success/*",
    "/classes/*/register/*cancelled/*",
    # Machine endpoints and files, never a page to open.
    "/admin/*",
    "/api/*",
    "/static/*",
    "/media/*",
    "/.well-known/*",
)

_FINGERPRINT = re.compile(r"(?:[0-9A-F]{2}:){31}[0-9A-F]{2}")


def is_excluded(path: str) -> bool:
    """Whether a link to ``path`` must stay in the browser rather than open the app."""
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in EXCLUDED_PATHS)


def android_fingerprints() -> list[str]:
    """The well formed SHA-256 signing certificate fingerprints from ``ANDROID_APP_LINK_SHA256``.

    Entries are comma separated, upper cased, colon separated hex pairs, as the Play Console
    shows them. A malformed entry is left out and logged as an error, so the file never vouches
    for a certificate nobody meant.
    """
    fingerprints = []
    for raw in settings.ANDROID_APP_LINK_SHA256.split(","):
        entry = raw.strip().upper()
        if not entry:
            continue
        if _FINGERPRINT.fullmatch(entry):
            fingerprints.append(entry)
        else:
            logger.error("ANDROID_APP_LINK_SHA256 entry %r is not a SHA-256 fingerprint; left out.", raw.strip())
    return fingerprints


def asset_links() -> list[dict[str, Any]]:
    """The ``assetlinks.json`` statement list: one statement, or none while no fingerprint is set."""
    fingerprints = android_fingerprints()
    if not fingerprints:
        return []
    return [
        {
            "relation": ["delegate_permission/common.handle_all_urls"],
            "target": {
                "namespace": "android_app",
                "package_name": ANDROID_PACKAGE,
                "sha256_cert_fingerprints": fingerprints,
            },
        }
    ]


def apple_app_site_association() -> dict[str, Any]:
    """The ``apple-app-site-association`` document: every path opens the app except ``EXCLUDED_PATHS``."""
    components: list[dict[str, Any]] = [{"/": pattern, "exclude": True} for pattern in EXCLUDED_PATHS]
    components.append({"/": "*"})
    return {"applinks": {"details": [{"appIDs": [IOS_APP_ID], "components": components}]}}
