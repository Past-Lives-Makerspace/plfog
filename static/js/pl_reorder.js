/*
 * Reorder rows by the Slideshow row controls (hub.css .pl-slide-grip and .pl-slide-move__btn): a grip
 * to drag on desktop and up and down arrows on touch, where native drag is unreliable and the grip
 * is hidden. Lifted from the Leadership Directory editor (#564) so it and Guild Settings > Staff
 * (#1535) move rows with one copy. Saving is the caller's: each helper calls back with the list the
 * row moved in.
 *
 *   plReorder.drag(root, '[data-listing-id]', function (list) { save(list); });
 *   var list = plReorder.move(button, '[data-listing-id]'); if (list) save(list);
 *
 * Loaded once per document from hub/base.html's head; a row only drops among its own siblings.
 */
(function () {
  if (window.plReorder) return;

  function siblings(row) {
    return Array.prototype.slice.call(row.parentElement.children);
  }

  window.plReorder = {
    // Drag from a row's grip and drop it on another row of the same list: it lands after a row
    // below it and before a row above it, as the Slideshow editor does.
    drag: function (root, rowSelector, onMoved) {
      var dragRow = null;

      function target(e) {
        if (!dragRow) return null;
        var row = e.target.closest && e.target.closest(rowSelector);
        if (!row || row === dragRow || row.parentElement !== dragRow.parentElement) return null;
        return row;
      }

      root.addEventListener('dragstart', function (e) {
        var grip = e.target.closest && e.target.closest('.pl-slide-grip');
        var row = grip && grip.closest(rowSelector);
        if (!row) return;
        dragRow = row;
        dragRow.classList.add('pl-slide-card--dragging');
        e.dataTransfer.effectAllowed = 'move';
        e.dataTransfer.setData('application/x-pl-reorder', '1');
      });
      root.addEventListener('dragend', function () {
        if (!dragRow) return;
        dragRow.classList.remove('pl-slide-card--dragging');
        siblings(dragRow).forEach(function (row) { row.classList.remove('pl-slide-card--drag-over'); });
        dragRow = null;
      });
      root.addEventListener('dragover', function (e) {
        var row = target(e);
        if (!row) return;
        e.preventDefault();
        siblings(row).forEach(function (other) {
          if (other !== row) other.classList.remove('pl-slide-card--drag-over');
        });
        row.classList.add('pl-slide-card--drag-over');
      });
      root.addEventListener('drop', function (e) {
        var row = target(e);
        if (!row) return;
        e.preventDefault();
        row.classList.remove('pl-slide-card--drag-over');
        var list = row.parentElement;
        var rows = siblings(row);
        if (rows.indexOf(dragRow) < rows.indexOf(row)) list.insertBefore(dragRow, row.nextElementSibling);
        else list.insertBefore(dragRow, row);
        onMoved(list);
      });
    },

    // An up or down arrow (data-move="up" or "down") swaps its row with the neighbour that way.
    // Returns the list it moved in, or null when the row is already at that end.
    move: function (button, rowSelector) {
      var row = button.closest(rowSelector);
      var list = row.parentElement;
      if (button.dataset.move === 'up') {
        if (!row.previousElementSibling) return null;
        list.insertBefore(row, row.previousElementSibling);
      } else {
        if (!row.nextElementSibling) return null;
        list.insertBefore(row.nextElementSibling, row);
      }
      return list;
    },
  };
})();
