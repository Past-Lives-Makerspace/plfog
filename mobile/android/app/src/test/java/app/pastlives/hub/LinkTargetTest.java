package app.pastlives.hub;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import java.net.URI;
import org.junit.Test;

public class LinkTargetTest {

    private static final URI ORIGIN = URI.create("https://members.pastlives.space");

    @Test
    public void resolvesARelativePathAgainstTheOrigin() {
        assertEquals(
            "https://members.pastlives.space/classes/admin/682/edit/",
            LinkTarget.resolve("/classes/admin/682/edit/", ORIGIN)
        );
    }

    @Test
    public void keepsTheQueryString() {
        assertEquals("https://members.pastlives.space/settings/?tab=account", LinkTarget.resolve("/settings/?tab=account", ORIGIN));
    }

    @Test
    public void acceptsAnAbsoluteUrlOnTheOrigin() {
        String link = "https://members.pastlives.space/guilds/13/donate-flyer/";
        assertEquals(link, LinkTarget.resolve(link, ORIGIN));
        assertEquals("https://MEMBERS.pastlives.space:443/home/", LinkTarget.resolve("https://MEMBERS.pastlives.space:443/home/", ORIGIN));
    }

    @Test
    public void refusesEverythingOffTheOrigin() {
        assertNull(LinkTarget.resolve("//evil.example/home/", ORIGIN));
        assertNull(LinkTarget.resolve("https://evil.example/home/", ORIGIN));
        assertNull(LinkTarget.resolve("https://members.pastlives.space.evil.example/", ORIGIN));
        assertNull(LinkTarget.resolve("https://members.pastlives.space@evil.example/", ORIGIN));
        assertNull(LinkTarget.resolve("https://user@members.pastlives.space/", ORIGIN));
        assertNull(LinkTarget.resolve("http://members.pastlives.space/home/", ORIGIN));
        assertNull(LinkTarget.resolve("https://members.pastlives.space:8443/home/", ORIGIN));
        assertNull(LinkTarget.resolve("javascript:alert(1)", ORIGIN));
        assertNull(LinkTarget.resolve("intent://home/#Intent;end", ORIGIN));
        assertNull(LinkTarget.resolve("home/", ORIGIN));
    }

    @Test
    public void refusesWhatTheParserRejects() {
        assertNull(LinkTarget.resolve("/\\evil.example/", ORIGIN));
        assertNull(LinkTarget.resolve("/home page/", ORIGIN));
        assertNull(LinkTarget.resolve("/home/\n", ORIGIN));
    }

    @Test
    public void refusesNothingToResolve() {
        assertNull(LinkTarget.resolve(null, ORIGIN));
        assertNull(LinkTarget.resolve("", ORIGIN));
        assertNull(LinkTarget.resolve("/home/", null));
    }

    @Test
    public void keepsSignInCallbacksAndStripeReturnsInTheBrowser() {
        String[] excluded = {
            "/accounts/login/",
            "/settings/discord/callback/?code=x",
            "/discord/link/callback/",
            "/facility-tours/google/callback/",
            "/o/authorize/",
            "/equipment/kiln/checkout/abc/cancelled/",
            "/classes/wheel-1/register/5/success/?reg=t",
            "/classes/wheel-1/register/success/",
            "/classes/wheel-1/register/5/cancelled/",
            "/late-fees/return/abc/",
            "/.well-known/assetlinks.json",
        };
        for (String path : excluded) {
            assertTrue(path, LinkTarget.isExcluded(LinkTarget.resolve(path, ORIGIN)));
        }
    }

    @Test
    public void opensMemberPagesInTheApp() {
        String[] opened = { "/", "/home/", "/guilds/13/donate-flyer/", "/classes/wheel-1/", "/classes/wheel-1/register/", "/equipment/kiln/" };
        for (String path : opened) {
            assertFalse(path, LinkTarget.isExcluded(LinkTarget.resolve(path, ORIGIN)));
        }
        assertFalse(LinkTarget.isExcluded("https://members.pastlives.space"));
    }
}
