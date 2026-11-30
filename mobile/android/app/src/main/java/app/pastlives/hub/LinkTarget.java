package app.pastlives.hub;

import java.net.URI;
import java.net.URISyntaxException;
import java.util.Locale;
import java.util.regex.Pattern;

/**
 * Decides whether a push notification's url or a tapped link may open inside the app (#1242).
 *
 * Plain Java with no Android types, so the JVM unit tests in src/test cover it.
 */
final class LinkTarget {

    /**
     * Paths that must finish in the browser that started them: sign in and OAuth callbacks, Stripe
     * Checkout returns, and machine endpoints. "*" matches any run of characters, slashes included.
     *
     * Keep this equal to EXCLUDED_PATHS in core/app_links.py, which also feeds the iOS association
     * file; tests/core/app_links_spec.py fails when the two differ.
     */
    static final String[] EXCLUDED_PATHS = {
        "/accounts/*",
        "/auth/relay/*",
        "/o/*",
        "/settings/discord/*",
        "/discord/*",
        "/facility-tours/google/*",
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
        "/admin/*",
        "/api/*",
        "/static/*",
        "/media/*",
        "/.well-known/*",
    };

    private static final Pattern[] EXCLUDED_PATTERNS = compile(EXCLUDED_PATHS);

    private LinkTarget() {}

    /**
     * The absolute URL to load for {@code raw}, or null when it must not be loaded.
     *
     * Accepts a path starting with a single "/" (resolved against {@code origin}) or an absolute URL
     * on exactly {@code origin}'s scheme, host and port with no user info. Everything else is refused:
     * a protocol relative "//host" path, another host, javascript: and other schemes, and anything
     * java.net.URI cannot parse (whitespace, backslashes, control characters). The same refusal
     * safeNavUrl applies in static/js/native-push.js, narrowed to this one origin.
     */
    static String resolve(String raw, URI origin) {
        if (raw == null || raw.isEmpty() || origin == null || origin.getHost() == null) {
            return null;
        }
        String candidate;
        if (raw.charAt(0) == '/') {
            if (raw.length() > 1 && raw.charAt(1) == '/') {
                return null;
            }
            candidate = origin.getScheme() + "://" + origin.getRawAuthority() + raw;
        } else {
            candidate = raw;
        }
        URI uri;
        try {
            uri = new URI(candidate);
        } catch (URISyntaxException e) {
            return null;
        }
        if (!sameOrigin(uri, origin)) {
            return null;
        }
        return uri.toString();
    }

    /** Whether {@code url}'s path is one that must stay in the browser. {@code url} comes from resolve(). */
    static boolean isExcluded(String url) {
        String path = URI.create(url).getPath();
        if (path == null || path.isEmpty()) {
            path = "/";
        }
        for (Pattern pattern : EXCLUDED_PATTERNS) {
            if (pattern.matcher(path).matches()) {
                return true;
            }
        }
        return false;
    }

    private static boolean sameOrigin(URI uri, URI origin) {
        return (
            uri.getScheme() != null &&
            uri.getScheme().equalsIgnoreCase(origin.getScheme()) &&
            uri.getHost() != null &&
            uri.getHost().toLowerCase(Locale.ROOT).equals(origin.getHost().toLowerCase(Locale.ROOT)) &&
            uri.getRawUserInfo() == null &&
            port(uri) == port(origin)
        );
    }

    private static int port(URI uri) {
        if (uri.getPort() != -1) {
            return uri.getPort();
        }
        return "http".equalsIgnoreCase(uri.getScheme()) ? 80 : 443;
    }

    private static Pattern[] compile(String[] globs) {
        Pattern[] patterns = new Pattern[globs.length];
        for (int i = 0; i < globs.length; i++) {
            StringBuilder regex = new StringBuilder();
            String[] parts = globs[i].split("\\*", -1);
            for (int j = 0; j < parts.length; j++) {
                if (j > 0) {
                    regex.append(".*");
                }
                regex.append(Pattern.quote(parts[j]));
            }
            patterns[i] = Pattern.compile(regex.toString());
        }
        return patterns;
    }
}
