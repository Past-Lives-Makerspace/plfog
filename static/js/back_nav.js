/* The hub's Back control (#1762).
 *
 * hub/base.html draws one "‹ Back" link at the top of every hub page below a sidebar
 * destination. Its href is the page's parent (hub/back_nav.py), which is where a member with
 * no history behind them goes: a page opened from an email, a push, a bookmark or a fresh
 * app launch. When the entry behind this one is a page of this site in this tab, the click
 * goes back to it instead, as the browser's own Back would, which the installed app and the
 * iOS shell do not have.
 *
 * "This site in this tab" is the Navigation API's answer: navigation.entries() lists only the
 * same-origin entries of this tab that run up to the current one, so an index above zero means
 * the one behind is ours. document.referrer cannot say it (a boosted navigation is a
 * pushState and never changes it) and history.length counts other sites. A browser without the
 * API follows the href, which is never wrong, only less precise.
 *
 * Loaded once per document from the head (FRONTEND.md, script loading). The listener is on
 * document in the capture phase, so it runs before htmx's boost handler on the link and stops
 * the click from reaching it; otherwise htmx would fetch the href as well.
 */
(function () {
    "use strict";

    function hasSiteHistory() {
        var nav = window.navigation;
        return !!(nav && nav.currentEntry && nav.currentEntry.index > 0);
    }

    document.addEventListener(
        "click",
        function (event) {
            var target = event.target;
            var link = target && target.closest ? target.closest("[data-pl-back]") : null;
            if (!link) return;
            // A modified click (new tab, new window) keeps the browser's own handling.
            if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            if (!hasSiteHistory()) return;
            event.preventDefault();
            event.stopPropagation();
            window.history.back();
        },
        true
    );
})();
