package app.pastlives.hub;

import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.net.Uri;
import android.os.Bundle;
import android.webkit.WebView;
import androidx.activity.OnBackPressedCallback;
import com.getcapacitor.BridgeActivity;
import java.net.URI;

/**
 * Opens the page a push notification or a member portal link is about (#1242).
 *
 * A tapped push launches this activity with the message's data as intent extras, its target in
 * "url"; a tapped https://members.pastlives.space link (an Android App Link) launches it with that
 * link as the intent data. Either way the page is loaded here, natively, rather than left to
 * static/js/native-push.js: that listener read correct on paper but left a cold start on Home in
 * the field, and native code does not depend on when the page's script runs.
 *
 * BridgeActivity.load() builds the bridge, whose constructor starts loading the server url, and
 * then calls onNewIntent(getIntent()). So on a cold start onNewIntent runs right after that first
 * load began, and a load posted from here supersedes it deterministically. On a warm tap Android
 * calls onNewIntent directly (launchMode singleTask).
 *
 * It also owns the phone's back button (#1673): back goes back a page, and only the first page
 * leaves the app.
 */
public class MainActivity extends BridgeActivity {

    /** The data key core/fcm.py send_fcm puts the target in. */
    static final String PUSH_URL_EXTRA = "url";

    private boolean creating;
    private boolean restoring;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        creating = true;
        // A recreated activity gets its original launch intent back; that tap was already handled.
        restoring = savedInstanceState != null;
        super.onCreate(savedInstanceState);
        creating = false;
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                WebView webView = bridge == null ? null : bridge.getWebView();
                boolean canGoBack = webView != null && webView.canGoBack();
                if (BackNavigation.decide(canGoBack) == BackNavigation.Action.GO_BACK) {
                    webView.goBack();
                } else {
                    // Background, not finish(): reopening shows the same page instead of a cold start.
                    moveTaskToBack(true);
                }
            }
        });
    }

    @Override
    protected void onNewIntent(Intent intent) {
        String target = null;
        if (intent != null && !(creating && restoring)) {
            target = takeTarget(intent);
        }
        super.onNewIntent(intent);
        if (target != null && bridge != null && bridge.getWebView() != null) {
            final WebView webView = bridge.getWebView();
            final String url = target;
            webView.post(() -> webView.loadUrl(url));
        }
    }

    /** The URL this intent asks the app to show, or null. Hands an excluded link to the browser. */
    private String takeTarget(Intent intent) {
        URI origin = serverOrigin();
        if (origin == null) {
            return null;
        }
        Uri link = intent.getData();
        if (Intent.ACTION_VIEW.equals(intent.getAction()) && link != null) {
            String target = LinkTarget.resolve(link.toString(), origin);
            if (target == null) {
                return null;
            }
            if (LinkTarget.isExcluded(target)) {
                // A sign in callback or a Stripe return must finish where it started.
                if (openInBrowser(link)) {
                    if (creating) {
                        finish(); // launched only for this link; go back to the browser
                    }
                    return null;
                }
                // No browser to hand it to: showing it here beats a dead tap.
            }
            return target;
        }
        String pushUrl = intent.getStringExtra(PUSH_URL_EXTRA);
        if (pushUrl == null) {
            return null;
        }
        // The push plugin builds its tap event from these extras next. Without the url there,
        // native-push.js has nothing to act on: an accepted url is not navigated to twice, and a
        // refused one is not handed on (its safeNavUrl accepts any https url, which the WebView
        // would then open in the browser).
        intent.removeExtra(PUSH_URL_EXTRA);
        return LinkTarget.resolve(pushUrl, origin);
    }

    private URI serverOrigin() {
        if (bridge == null || bridge.getServerUrl() == null) {
            return null;
        }
        try {
            return URI.create(bridge.getServerUrl());
        } catch (IllegalArgumentException e) {
            return null;
        }
    }

    /**
     * Opens the link in a browser, never in this app. A plain VIEW intent would resolve straight
     * back here, since the app is the verified handler for its host, so the browser is named.
     */
    private boolean openInBrowser(Uri link) {
        String browser = browserPackage();
        if (browser == null) {
            return false;
        }
        Intent open = new Intent(Intent.ACTION_VIEW, link);
        open.addCategory(Intent.CATEGORY_BROWSABLE);
        open.setPackage(browser);
        open.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        try {
            startActivity(open);
            return true;
        } catch (ActivityNotFoundException e) {
            return false;
        }
    }

    /** The default browser's package, else any browser that is not this app, else null. */
    private String browserPackage() {
        PackageManager pm = getPackageManager();
        Intent probe = new Intent(Intent.ACTION_VIEW, Uri.parse("https://example.com/"));
        probe.addCategory(Intent.CATEGORY_BROWSABLE);
        ResolveInfo preferred = pm.resolveActivity(probe, PackageManager.MATCH_DEFAULT_ONLY);
        if (preferred != null && preferred.activityInfo != null && isOtherApp(preferred.activityInfo.packageName)) {
            return preferred.activityInfo.packageName;
        }
        for (ResolveInfo candidate : pm.queryIntentActivities(probe, 0)) {
            if (candidate.activityInfo != null && isOtherApp(candidate.activityInfo.packageName)) {
                return candidate.activityInfo.packageName;
            }
        }
        return null;
    }

    private boolean isOtherApp(String packageName) {
        // "android" is the system chooser, returned when no default browser is set.
        return packageName != null && !packageName.equals(getPackageName()) && !packageName.equals("android");
    }
}
