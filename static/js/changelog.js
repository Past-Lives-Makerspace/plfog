/* The changelog's body, loaded on first open (#1436), and its pager (#709).
 *
 * A page carries only an empty container (includes/_changelog_pages.html) whose data-changelog-src names
 * changelog_pages for this release. plChangelog.load(root) fetches it once, pages it five releases at a time,
 * and resolves with the root, which then has root.plShowPage(n) and root.plShowEntry(id) as before.
 * plChangelog.open() shows the plain changelog modal (includes/changelog_modal.html) and loads it; a
 * #changelog-<slug> link (the "it's live" notice, #693) opens that modal on the page holding the entry.
 * The Spotlight's Details panel (hub/partials/_spotlight_expanded.html) calls load itself.
 * Plain script, no htmx or Alpine: the login pages and the Unfold admin have neither.
 */
(function () {
    if (window.plChangelog) return;

    var PER_PAGE = 5;

    function page(root) {
        var entries = Array.prototype.slice.call(root.querySelectorAll("[data-changelog-entry]"));
        var pages = Math.max(1, Math.ceil(entries.length / PER_PAGE));
        var newer = root.querySelector("[data-changelog-newer]");
        var older = root.querySelector("[data-changelog-older]");
        var label = root.querySelector("[data-changelog-label]");
        var current = 0;
        root.plShowPage = function (number) {
            current = Math.max(0, Math.min(number, pages - 1));
            entries.forEach(function (entry, index) {
                entry.hidden = Math.floor(index / PER_PAGE) !== current;
                entry.classList.toggle("changelog-entry--first", index === current * PER_PAGE);
            });
            root.dataset.page = String(current + 1);
            newer.disabled = current === 0;
            older.disabled = current === pages - 1;
            label.textContent = "Page " + (current + 1) + " of " + pages;
        };
        root.plShowEntry = function (id) {
            var entry = root.querySelector("#" + CSS.escape(id));
            var index = entries.indexOf(entry);
            if (index < 0) return null;
            root.plShowPage(Math.floor(index / PER_PAGE));
            return entry;
        };
        // A new page starts at the top of whatever scrolls it, so Back and the first entry show.
        function toTop() {
            var scroller = root.closest(".pl-modal, .changelog-modal__body");
            if (scroller) scroller.scrollTop = 0;
            else root.scrollIntoView({ block: "start" });
        }
        newer.addEventListener("click", function () { root.plShowPage(current - 1); toTop(); });
        older.addEventListener("click", function () { root.plShowPage(current + 1); toTop(); });
        root.plShowPage(0);
    }

    // One fetch per container, in flight or done; a failed one is forgotten, so the next open tries again.
    // A redirect is an error, never a page swapped into the changelog. Rejects when there is no container.
    function load(root) {
        if (!root) return Promise.reject(new Error("no changelog container"));
        if (!root.plLoaded) {
            root.plLoaded = fetch(root.dataset.changelogSrc, { credentials: "same-origin", redirect: "error" })
                .then(function (response) {
                    if (!response.ok) throw new Error("changelog " + response.status);
                    return response.text();
                })
                .then(function (html) {
                    root.innerHTML = html;
                    page(root);
                    return root;
                })
                .catch(function (error) {
                    root.plLoaded = null;
                    throw error;
                });
        }
        return root.plLoaded;
    }

    // The plain modal shows only once its entries are in, so it never opens empty; if they cannot load it stays
    // closed and the next press tries again. Resolves either way, so an onclick needs no catch.
    function open() {
        var modal = document.getElementById("changelog-modal");
        return load(document.getElementById("changelog-modal-pages")).then(function (root) {
            modal.style.display = "flex";
            return root;
        }).catch(function () {
            return null;
        });
    }

    window.plChangelog = { load: load, open: open };

    // Warm the fetch when a hand heads for a trigger (a version badge, the Spotlight's Details), so the entries are
    // usually there by the click; opening still loads them if not. Nothing loads with the page itself. The listener
    // stays on the document, so the container a boosted navigation swaps in is warmed too.
    var TRIGGERS = ".site-version-badge, .pl-badge--version, [data-spotlight-details]";
    var WARM_EVENTS = ["pointerover", "focusin", "touchstart"];
    function warm(event) {
        if (!event.target.closest || !event.target.closest(TRIGGERS)) return;
        var root = document.querySelector("[data-changelog-pages]");
        if (!root || root.plLoaded) return;
        load(root).catch(function () {});
    }
    WARM_EVENTS.forEach(function (name) { document.addEventListener(name, warm, { capture: true, passive: true }); });

    // A member's hub page opens the link in the Spotlight instead (hub/partials/_spotlight_expanded.html).
    function openLinkedEntry() {
        var hash = window.location.hash;
        var pages = document.getElementById("changelog-modal-pages");
        if (hash.indexOf("#changelog-") !== 0 || !pages || document.querySelector("[data-spotlight-panel]")) return;
        load(pages).then(function (root) {
            var entry = root.plShowEntry(hash.slice(1));
            if (!entry) return;
            document.getElementById("changelog-modal").style.display = "flex";
            entry.scrollIntoView({ block: "start" });
        }).catch(function () {});
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", openLinkedEntry);
    else openLinkedEntry();
})();
