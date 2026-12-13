package app.pastlives.hub;

/**
 * What the phone's back button does in the app (#1673).
 *
 * Capacitor's BridgeActivity handles no back press, and @capacitor/app (whose default would go
 * back in the WebView) is not installed, so Android's own default ran: the root activity closed
 * and every back press left the app. MainActivity asks this instead.
 */
final class BackNavigation {

    enum Action {
        /** Go to the previous page in the WebView's history. */
        GO_BACK,
        /** Nothing to go back to: send the app to the background, the way Android leaves a root screen. */
        LEAVE_APP
    }

    private BackNavigation() {}

    static Action decide(boolean webViewCanGoBack) {
        return webViewCanGoBack ? Action.GO_BACK : Action.LEAVE_APP;
    }
}
