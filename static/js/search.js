// Top bar search (#1477): the box opened from the top bar's magnifier, Ctrl+K, Cmd+K or / (outside a
// text field). Loaded once per document from hub/base.html's <head>, deferred, and delegated on
// document, so it survives every boosted arrival. Plain ES5.
//
// The index is the viewer's own list from hub_search_index (core/search.py), already filtered to
// what they may reach, fetched on the first open and kept for the document: a View As change
// reloads the page, which drops it. Matching runs here, on that list:
//   - every query word must match a word of the entry, in any order;
//   - a word matches exactly, as the start of a word ("orient"), or, for a word of 5 letters or
//     more, with one letter wrong, missing, extra or swapped ("orientaion"); a plural s is ignored;
//   - the title counts most, then the entry's keywords (its synonyms: "stop emails"), then where
//     it lives, then its one line and its steps, so a name match ranks above a steps match.
// Choosing a result follows its link, a boosted navigation that carries ?show=<target> when the
// entry names a control; guidance.js and plTour.show ring it on arrival.
(function () {
  if (window.plSearch) return;

  var MODAL = 'search';
  var WEIGHTS = { title: 8, keywords: 4, where: 2, what: 1, text: 1 };
  var index = null; // the viewer's entries, each with its words prepared, once loaded
  var loading = null;
  var results = [];
  var selected = 0;

  function words(text) {
    return String(text || '').toLowerCase().split(/[^a-z0-9]+/).filter(function (word) { return word; }).map(stem);
  }

  function stem(word) {
    return word.length > 3 && word.charAt(word.length - 1) === 's' ? word.slice(0, -1) : word;
  }

  // Whether a and b differ by at most one letter changed, added, removed or two neighbours swapped.
  function nearly(a, b) {
    if (Math.abs(a.length - b.length) > 1) return false;
    var i = 0;
    while (i < a.length && i < b.length && a.charAt(i) === b.charAt(i)) i++;
    if (a.length === b.length) {
      if (i === a.length || a.slice(i + 1) === b.slice(i + 1)) return true;
      return a.charAt(i) === b.charAt(i + 1) && a.charAt(i + 1) === b.charAt(i) && a.slice(i + 2) === b.slice(i + 2);
    }
    return a.length > b.length ? a.slice(i + 1) === b.slice(i) : a.slice(i) === b.slice(i + 1);
  }

  // How much of ``word`` a query word of 5 letters or more matches with one letter off, or 0.
  function typoLength(query, word) {
    if (query.length < 5) return 0;
    for (var cut = query.length - 1; cut <= query.length + 1; cut++) {
      if (cut <= word.length && nearly(query, word.slice(0, cut))) return cut;
    }
    return 0;
  }

  // How well one query word matches one entry word: 3 the same, 2 its start, 1 one letter off, 0 not at all.
  function wordScore(query, word) {
    if (query === word) return 3;
    if (word.indexOf(query) === 0) return 2;
    return typoLength(query, word) ? 1 : 0;
  }

  function prepare(entry) {
    return {
      entry: entry,
      title: words(entry.title),
      keywords: (entry.keywords || []).map(function (phrase) { return { phrase: phrase, words: words(phrase) }; }),
      where: words(entry.where),
      what: words(entry.what),
      text: words(entry.text),
    };
  }

  function best(query, list) {
    var top = 0;
    for (var i = 0; i < list.length && top < 3; i++) top = Math.max(top, wordScore(query, list[i]));
    return top;
  }

  // One prepared entry against the query words: its score and the keyword that matched, or null.
  function score(item, queries) {
    var total = 0;
    var because = '';
    var inTitle = true;
    for (var q = 0; q < queries.length; q++) {
      var query = queries[q];
      var top = WEIGHTS.title * best(query, item.title);
      if (!top) inTitle = false;
      for (var k = 0; k < item.keywords.length; k++) {
        var viaKeyword = WEIGHTS.keywords * best(query, item.keywords[k].words);
        if (viaKeyword > top) { top = viaKeyword; because = because || item.keywords[k].phrase; }
      }
      top = Math.max(top, WEIGHTS.where * best(query, item.where), WEIGHTS.what * best(query, item.what), WEIGHTS.text * best(query, item.text));
      if (!top) return null;
      total += top;
    }
    return { item: item, score: total, because: inTitle ? '' : because };
  }

  // The entries matching ``text``, best first, ties in index order. Public for the specs.
  function match(entries, text) {
    var queries = words(text);
    if (!queries.length) return [];
    var found = [];
    for (var i = 0; i < entries.length; i++) {
      var hit = score(entries[i].entry ? entries[i] : prepare(entries[i]), queries);
      if (hit) { hit.order = i; found.push(hit); }
    }
    found.sort(function (a, b) { return b.score - a.score || a.order - b.order; });
    return found.map(function (hit) { return { entry: hit.item.entry, because: hit.because }; });
  }

  // ── drawing ──────────────────────────────────────────────────────────
  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  // The title with the part each query word matched wrapped in <mark>.
  function markTitle(title, queries) {
    var node = el('div', 'pl-search__title');
    var parts = String(title).split(/([^A-Za-z0-9]+)/);
    for (var p = 0; p < parts.length; p++) {
      var part = parts[p];
      var word = stem(part.toLowerCase());
      var length = 0;
      for (var q = 0; q < queries.length && part; q++) {
        var found = wordScore(queries[q], word);
        if (found === 3) length = Math.max(length, word.length);
        else if (found === 2) length = Math.max(length, queries[q].length);
        else if (found) length = Math.max(length, typoLength(queries[q], word));
      }
      if (length) {
        node.appendChild(el('mark', '', part.slice(0, length)));
        if (part.length > length) node.appendChild(document.createTextNode(part.slice(length)));
      } else if (part) {
        node.appendChild(document.createTextNode(part));
      }
    }
    return node;
  }

  function parts() {
    return { input: document.querySelector('[data-search-input]'), body: document.querySelector('[data-search-body]') };
  }

  function message(body, line, action) {
    var box = el('div', 'pl-search__empty');
    box.appendChild(el('p', '', line));
    if (action) box.appendChild(action);
    body.appendChild(box);
  }

  function draw() {
    var found = parts();
    if (!found.input || !found.body) return;
    var input = found.input;
    var body = found.body;
    var text = input.value.trim();
    body.textContent = '';
    results = [];
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
    if (index === false) {
      var retry = el('button', 'pl-btn pl-btn--secondary pl-btn--sm', 'Try Again');
      retry.type = 'button';
      retry.setAttribute('data-search-retry', '');
      return message(body, 'Search is unavailable right now. Try again.', retry);
    }
    if (!text) return message(body, 'Type what you are looking for, like door code, orientations or notifications.');
    if (index === null) return message(body, 'Loading…');
    results = match(index, text);
    if (!results.length) {
      var help = input.getAttribute('data-help-url');
      var link = null;
      if (help) {
        link = el('a', 'pl-btn pl-btn--secondary pl-btn--sm', 'Search the Help Guides');
        link.href = help + '?q=' + encodeURIComponent(text);
      }
      return message(body, 'No matches for “' + text + '”.', link);
    }
    var queries = words(text);
    selected = 0;
    var list = el('ul', 'pl-search__list');
    list.id = 'pl-search-list';
    list.setAttribute('role', 'listbox');
    results.forEach(function (result, i) {
      var item = el('li');
      item.setAttribute('role', 'presentation');
      var link = el('a', 'pl-search__item');
      link.id = 'pl-search-option-' + i;
      link.href = result.entry.url;
      link.setAttribute('role', 'option');
      link.setAttribute('data-search-result', result.entry.key);
      link.appendChild(markTitle(result.entry.title, queries));
      link.appendChild(el('div', 'pl-search__where', result.entry.where));
      link.appendChild(el('div', 'pl-search__what', result.entry.what));
      if (result.because) {
        var because = el('div', 'pl-search__because', 'Matches ');
        because.appendChild(el('b', '', result.because));
        link.appendChild(because);
      }
      item.appendChild(link);
      list.appendChild(item);
    });
    body.appendChild(list);
    input.setAttribute('aria-expanded', 'true');
    choose(0);
  }

  function choose(i) {
    var options = document.querySelectorAll('[data-search-result]');
    if (!options.length) return;
    selected = (i + options.length) % options.length;
    Array.prototype.forEach.call(options, function (option, n) { option.setAttribute('aria-selected', n === selected ? 'true' : 'false'); });
    options[selected].scrollIntoView({ block: 'nearest' });
    parts().input.setAttribute('aria-activedescendant', options[selected].id);
  }

  // ── loading and opening ──────────────────────────────────────────────
  function load() {
    if (index || loading) return;
    var input = parts().input;
    if (!input) return;
    index = null;
    loading = fetch(input.getAttribute('data-index-url'), { credentials: 'same-origin', headers: { Accept: 'application/json' } })
      .then(function (response) {
        if (!response.ok) throw new Error('search index ' + response.status);
        return response.json();
      })
      .then(function (data) { index = data.entries.map(prepare); })
      .catch(function () { index = false; })
      .then(function () { loading = null; draw(); });
  }

  function open() {
    window.dispatchEvent(new CustomEvent('open-modal', { detail: MODAL }));
    if (index === false) index = null;
    load();
    draw();
    window.setTimeout(function () {
      var input = parts().input;
      if (input) { input.focus(); input.select(); }
    }, 0);
  }

  function typing(target) {
    if (!target) return false;
    var tag = target.tagName;
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable;
  }

  document.addEventListener('keydown', function (event) {
    if (!document.querySelector('[data-search-open]')) return; // a page with no search control
    var key = event.key;
    // Ctrl+K and Cmd+K open search outside a field; inside one (an input, a textarea, a select or an
    // editor such as Quill, whose link tooltip and the Mac's kill to end of line use it) the key is the
    // field's. In the search box's own input it does nothing, so the browser's address bar stays shut.
    if ((key === 'k' || key === 'K') && (event.ctrlKey || event.metaKey) && !event.altKey) {
      var own = event.target && event.target.hasAttribute && event.target.hasAttribute('data-search-input');
      if (own) { event.preventDefault(); return; }
      if (typing(event.target)) return;
      event.preventDefault();
      open();
      return;
    }
    if (key === '/' && !event.ctrlKey && !event.metaKey && !event.altKey && !typing(event.target)) {
      event.preventDefault();
      open();
      return;
    }
    if (!event.target || !event.target.hasAttribute || !event.target.hasAttribute('data-search-input')) return;
    if (key === 'ArrowDown' || key === 'ArrowUp') {
      event.preventDefault();
      choose(selected + (key === 'ArrowDown' ? 1 : -1));
    } else if (key === 'Enter') {
      event.preventDefault();
      var options = document.querySelectorAll('[data-search-result]');
      if (options[selected]) options[selected].click();
    }
  });

  document.addEventListener('input', function (event) {
    if (event.target && event.target.hasAttribute && event.target.hasAttribute('data-search-input')) draw();
  });

  document.addEventListener('click', function (event) {
    var target = event.target;
    if (!target || !target.closest) return;
    if (target.closest('[data-search-open]')) open();
    else if (target.closest('[data-search-retry]')) open();
    else if (target.closest('[data-search-result]')) window.dispatchEvent(new CustomEvent('close-modal', { detail: MODAL }));
  });

  // The key hint says Cmd on a Mac.
  function macKeys() {
    if (!/Mac|iPhone|iPad/.test(navigator.platform || '')) return;
    Array.prototype.forEach.call(document.querySelectorAll('[data-search-keys]'), function (keys) { keys.textContent = '⌘ K'; });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', macKeys);
  else macKeys();
  document.addEventListener('htmx:afterSettle', macKeys);

  window.plSearch = { match: match, open: open };
})();
