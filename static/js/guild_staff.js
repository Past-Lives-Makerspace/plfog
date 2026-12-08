/*
 * Guild Settings > Staff (#1535): the Guild Staff list reorders by the grip (desktop) and the up and
 * down arrows (touch), through static/js/pl_reorder.js, and every move saves the whole order at once
 * through the page's own save queue and pill (plGuildAutosave, static/js/guild_autosave.js). The
 * order goes to the list's data-order-url as ``order=row:12,row:7,...``: a 204 is saved; a 409 means
 * the list changed since the page loaded, its toast says so, and the page reloads.
 *
 * A member holding two titles has two rows and so two Class Reviewer switches; the switch is the
 * member's, so a saved flip sets its twins too.
 *
 * Loaded once per document from hub/base.html's head and delegated on document, so a boosted
 * arrival at Guild Settings needs nothing bound again.
 */
(function () {
  if (window.plGuildStaffBound) return;
  window.plGuildStaffBound = true;

  var ITEM = '[data-staff-item]';

  function saveOrder(list) {
    var editor = list.closest('[data-guild-autosave]').plGuildAutosave;
    editor.enqueue(async function () {
      // Read when the save runs, not when it was queued: a second move may have followed.
      var order = Array.prototype.map.call(list.querySelectorAll(':scope > ' + ITEM), function (el) {
        return el.dataset.staffItem;
      });
      var body = new FormData();
      body.append('order', order.join(','));
      var response = await editor.post(list.dataset.orderUrl, body);
      if (response.ok) {
        editor.done();
      } else if (response.status === 409) {
        editor.state = 'saved';
        setTimeout(function () { window.location.reload(); }, 1500);
      } else {
        editor.reason = 'http';
        editor.state = 'error';
      }
    });
  }

  // pl_reorder.js is the head script before this one; both are deferred, so it has run by now.
  window.plReorder.drag(document, '[data-staff-list] > ' + ITEM, saveOrder);

  document.addEventListener('click', function (e) {
    var button = e.target.closest && e.target.closest('[data-staff-list] [data-move]');
    if (!button) return;
    var list = window.plReorder.move(button, ITEM);
    if (list) saveOrder(list);
  });

  document.addEventListener('htmx:afterRequest', function (e) {
    var input = e.detail.elt;
    var row = input.closest && input.closest('[data-class-reviewer-row]');
    if (!row || !e.detail.successful) return;
    document.querySelectorAll('[data-class-reviewer-row="' + row.dataset.classReviewerRow + '"] input[type="checkbox"]').forEach(function (twin) {
      twin.checked = input.checked;
    });
  });
})();
