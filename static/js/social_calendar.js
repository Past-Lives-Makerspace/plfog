/* Post popup (#1457): clicking a post on the Content Calendar or in My Submissions opens it over the page instead of
 * leaving the page.
 *
 * Every link marked data-social-cal-open (the calendar's thumbnails and list rows, and My Submissions' rows) loads the
 * post page's popup version (social.team_views.post ?popup=1) into the page's <dialog>. ?return= is
 * this page, so each form inside sends you back here. Alpine starts the popup's Copy Caption
 * and Share parts as they land. A modified click (new tab) is left alone; the dialog closes on its
 * Close button, Escape, or a click on the dimmed backdrop.
 *
 * Loaded once, deferred, from hub/base.html's <head> (FRONTEND.md, Scripts under hx-boost).
 */
(function () {
  "use strict";

  function dialogParts() {
    var dialog = document.querySelector("[data-social-dialog]");
    return dialog ? { dialog: dialog, body: dialog.querySelector("[data-social-dialog-body]") } : null;
  }

  function open(href, parts) {
    var url = new URL(href, window.location.origin);
    url.searchParams.set("popup", "1");
    url.searchParams.set("return", window.location.pathname + window.location.search);
    parts.body.innerHTML = '<p class="pl-social-dialog__loading">Loading…</p>';
    if (!parts.dialog.open) parts.dialog.showModal();
    fetch(url, { credentials: "same-origin" })
      .then(function (response) {
        if (!response.ok) throw new Error(String(response.status));
        return response.text();
      })
      .then(function (html) { parts.body.innerHTML = html; })
      .catch(function () {
        parts.body.innerHTML = '<p class="pl-social-dialog__loading">That post didn’t load. <a href="' + href + '">Open it on its own page</a>.</p>';
      });
  }

  document.addEventListener("click", function (event) {
    var parts = dialogParts();
    if (!parts) return;
    if (event.target.closest("[data-social-popup-close]") || event.target === parts.dialog) {
      parts.dialog.close();
      return;
    }
    var link = event.target.closest("a[data-social-cal-open]");
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) return;
    event.preventDefault();
    open(link.href, parts);
  });
})();
