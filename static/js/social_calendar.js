/* Post popup (#1457): clicking a post on the Content Calendar or in My Submissions opens it over the page instead of
 * leaving the page.
 *
 * Every link marked data-social-cal-open (the calendar's thumbnails and list rows, and My Submissions' rows) loads the
 * post page's popup version (social.team_views.post ?popup=1) into the page's <dialog>. ?return= is
 * this page, so each form inside sends you back here. Alpine starts the popup's Copy Caption
 * and Share parts as they land. A modified click (new tab) is left alone; the dialog closes on its
 * Close button, Escape, or a click on the dimmed backdrop.
 *
 * Edit Layout (Morlock, 2026-12-05) stays in the popup too: its button is one of these links, so the
 * editor (social.team_views.layout ?popup=1) loads into the same <dialog>. The first time an editor lands
 * this loads static/js/square_cropper.js and boots it on the popup; Save (a form marked
 * data-social-popup-form) is sent in the background and whatever comes back, the redrawn post or the
 * editor with its mistake, replaces the popup's contents. The calendar never leaves the screen. Opened from an
 * Inbox card the save answers with X-Social-Go naming the Inbox (#1551), and the browser goes there instead.
 *
 * Loaded once, deferred, from hub/base.html's <head> (FRONTEND.md, Scripts under hx-boost).
 */
(function () {
  "use strict";

  function dialogParts() {
    var dialog = document.querySelector("[data-social-dialog]");
    return dialog ? { dialog: dialog, body: dialog.querySelector("[data-social-dialog-body]") } : null;
  }

  /* Wire up whatever just landed in the popup: today only Edit Layout's square cropper. */
  function arrived(parts) {
    var editor = parts.body.querySelector("[data-square-layout]");
    // The editor needs room for the photo and the framed slide side by side: the popup widens for it
    // (pl-social-dialog--editor) and goes back to post size for everything else.
    parts.dialog.classList.toggle("pl-social-dialog--editor", !!editor);
    if (!editor) return;
    if (window.plSquareCropper) { window.plSquareCropper.boot(parts.body); return; }
    var script = document.createElement("script");
    script.src = editor.getAttribute("data-square-script");
    script.onload = function () { window.plSquareCropper.boot(parts.body); };
    document.head.appendChild(script);
  }

  function show(html, parts) {
    parts.body.innerHTML = html;
    arrived(parts);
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
      .then(function (html) { show(html, parts); })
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

  document.addEventListener("submit", function (event) {
    var parts = dialogParts();
    var form = event.target.closest("form[data-social-popup-form]");
    if (!parts || !form || !parts.dialog.contains(form)) return;
    event.preventDefault();
    var button = form.querySelector('[type="submit"]');
    if (button) { button.disabled = true; button.textContent = "Saving…"; }
    fetch(form.action, { method: "POST", body: new FormData(form), credentials: "same-origin" })
      .then(function (response) {
        if (!response.ok) throw new Error(String(response.status));
        // A save that names a whole page to go back to (Edit Layout from an Inbox card, #1551) goes there.
        var go = response.headers.get("X-Social-Go");
        if (go) {
          window.location.assign(go);
          return null;
        }
        return response.text();
      })
      .then(function (html) { if (html !== null) show(html, parts); })
      .catch(function () {
        if (button) { button.disabled = false; button.textContent = "Save Layout"; }
        var note = document.createElement("p");
        note.className = "pl-social-crop__error";
        note.setAttribute("role", "alert");
        note.textContent = "That didn’t save. Try again.";
        form.prepend(note);
      });
  });
})();
