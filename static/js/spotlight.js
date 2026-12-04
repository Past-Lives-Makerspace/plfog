/* The Spotlight's version card (#709, static since #935): Details and the version pill open the panel.
 *
 * An Alpine store, registered from hub/base.html's head before Alpine: expand() opens Details
 * (components/modal.html "spotlight-expanded"), and showChange(anchor) opens it on the changelog,
 * at the entry with that id ("" for the newest page), once the changelog has loaded.
 */
(function () {
    function registerStore() {
        window.Alpine.store("spotlight", {
            expand() {
                window.dispatchEvent(new CustomEvent("open-modal", { detail: "spotlight-expanded" }));
            },
            // Opens only once the changelog has loaded (#1436), so the panel never shows it empty; a failed load
            // opens nothing and the next press tries again.
            showChange(anchor) {
                var store = this;
                window.plChangelog.load(document.getElementById("spotlight-changelog")).then(function () {
                    window.dispatchEvent(new CustomEvent("spotlight-changelog", { detail: anchor }));
                    store.expand();
                }).catch(function () {});
            },
        });
    }

    if (window.Alpine) {
        registerStore();
    } else {
        document.addEventListener("alpine:init", registerStore);
    }
})();
