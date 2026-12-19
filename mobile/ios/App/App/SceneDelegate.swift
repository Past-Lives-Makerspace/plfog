import UIKit
import Capacitor

// iOS 27 ends an app built with the iOS 27 SDK at launch unless it adopts the scene lifecycle
// (UIKit traps in _UIApplicationEvaluateRuntimeIssueForNoSceneLifecycleAdoption). This is that
// adoption, wired up by UIApplicationSceneManifest in Info.plist.
//
// The window is not built here. The manifest names Main.storyboard, so UIKit creates the window,
// sets it on this delegate and loads the storyboard's CAPBridgeViewController, exactly as
// UIMainStoryboardFile did before. Building one in code as well would start a second bridge.
class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options connectionOptions: UIScene.ConnectionOptions) {
        SceneDelegateProxy.shared.scene(scene, willConnectTo: session, options: connectionOptions)

        // A swipe from the left edge goes back a page (#1762), as Safari's does. WKWebView ships with
        // it off and Capacitor has no setting for it, so turn it on once the bridge has its web view.
        var swipeToken: NSObjectProtocol?
        swipeToken = NotificationCenter.default.addObserver(forName: .capacitorViewDidAppear, object: nil, queue: .main) { [weak self] _ in
            if let swipeToken {
                NotificationCenter.default.removeObserver(swipeToken)
            }
            (self?.window?.rootViewController as? CAPBridgeViewController)?.webView?.allowsBackForwardNavigationGestures = true
        }

        // A Universal Link that launched the app. The bridge has not loaded its first page yet, so
        // wait for its first viewDidAppear, the same moment Capacitor's proxy replays these.
        let links = connectionOptions.userActivities.compactMap(Self.universalLink)
        if let link = links.last {
            var token: NSObjectProtocol?
            token = NotificationCenter.default.addObserver(forName: .capacitorViewDidAppear, object: nil, queue: .main) { [weak self] _ in
                if let token {
                    NotificationCenter.default.removeObserver(token)
                }
                self?.show(link)
            }
        }
    }

    // Under scenes UIKit delivers opened URLs and universal links here, not to the app delegate.
    func scene(_ scene: UIScene, openURLContexts URLContexts: Set<UIOpenURLContext>) {
        SceneDelegateProxy.shared.scene(scene, openURLContexts: URLContexts)
    }

    func scene(_ scene: UIScene, continue userActivity: NSUserActivity) {
        SceneDelegateProxy.shared.scene(scene, continue: userActivity)
        if let link = Self.universalLink(userActivity) {
            show(link)
        }
    }

    // A tapped https://members.pastlives.space link (#1242). iOS only hands over the paths
    // /.well-known/apple-app-site-association gives this app (core/app_links.py), so the sign in
    // callbacks and Stripe returns it excludes never arrive here; this check refuses anything
    // that is not the app's own server, whatever the association file says.
    private static func universalLink(_ activity: NSUserActivity) -> URL? {
        guard activity.activityType == NSUserActivityTypeBrowsingWeb,
              let url = activity.webpageURL,
              url.scheme?.lowercased() == "https",
              url.host?.lowercased() == "members.pastlives.space",
              url.user == nil,
              url.port == nil || url.port == 443 else {
            return nil
        }
        return url
    }

    private func show(_ url: URL) {
        guard let bridgeViewController = window?.rootViewController as? CAPBridgeViewController else {
            return
        }
        bridgeViewController.loadViewIfNeeded()
        bridgeViewController.webView?.load(URLRequest(url: url))
    }
}
