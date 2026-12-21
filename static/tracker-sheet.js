/* Aniyomi-style tracker sheet, shared by the library and the Extensions hub.
 * Loaded on first use. Shows only the viewer's connected trackers; each can be
 * linked to a title through a rich search, then edited in place (status,
 * progress, score, dates). Syncing is forward-only and runs on the server.
 */
(function () {
  'use strict';

  var CSS_HREF = '/static/tracker-sheet.css';
  var STATUS_LABELS = {
    watching: 'Watching', completed: 'Completed', on_hold: 'On hold',
    dropped: 'Dropped', planning: 'Plan to watch', rewatching: 'Rewatching'
  };
  var BADGES = { anilist: 'AL', mal: 'MAL', trakt: 'T' };
  var BACK_CODES = { 10009: 1, 461: 1 };

  var current = null;

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) { node.className = cls; }
    if (text != null) { node.textContent = String(text); }
    return node;
  }

  function ensureCss() {
    if (document.querySelector('link[href="' + CSS_HREF + '"]')) { return; }
    var link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = CSS_HREF;
    document.head.appendChild(link);
  }

  function request(opts, method, url, body) {
    var target = url;
    if (opts.profile != null && method === 'GET') {
      target += (target.indexOf('?') === -1 ? '?' : '&') + 'profile=' + encodeURIComponent(opts.profile);
    }
    var init = { method: method, credentials: 'same-origin', headers: { Accept: 'application/json' } };
    if (body) {
      if (opts.profile != null) { body.profile = opts.profile; }
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    return fetch(target, init).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (data) {
        if (!resp.ok) { throw new Error((data && data.error) || ('Request failed (' + resp.status + ')')); }
        return data || {};
      });
    });
  }

  function skeletonRows(box, count, cls) {
    for (var i = 0; i < count; i++) {
      var row = el('div', 'ts-skel ' + (cls || 'ts-skel-row'));
      row.setAttribute('aria-hidden', 'true');
      box.appendChild(row);
    }
  }

  function thumb(url, letter, cls) {
    var box = el('div', 'ts-thumb ' + (cls || ''));
    box.appendChild(el('span', 'ts-thumb-letter', (letter || '?').charAt(0).toUpperCase()));
    if (url) {
      var img = el('img');
      img.alt = '';
      img.loading = 'lazy';
      img.decoding = 'async';
      img.onerror = function () { if (img.parentNode) { img.parentNode.removeChild(img); } };
      img.src = url;
      box.appendChild(img);
    }
    return box;
  }

  function scoreOptions(max, step) {
    var out = [];
    for (var v = step; v <= max + 1e-9; v += step) { out.push(Math.round(v * 10) / 10); }
    return out;
  }

  function summarizeApplied(applied) {
    if (!applied) { return ''; }
    var parts = [];
    if (applied.marked) {
      var range = applied.marked_labels && applied.marked_labels.length
        ? ' (' + applied.marked_labels.join('\u2013') + ')' : '';
      parts.push('Marked ' + applied.marked + (applied.marked === 1 ? ' episode' : ' episodes') +
        ' watched' + range + (applied.from && applied.from.length ? ' from ' + applied.from.join(' & ') : ''));
    }
    if (applied.pushed && applied.pushed.length) {
      parts.push('Updated ' + applied.pushed.join(' & '));
    }
    return parts.join(' \u00b7 ');
  }

  function seasonLabel(num) {
    return num === 0 ? 'Specials' : ('Season ' + num);
  }

  function Sheet(opts) {
    this.opts = opts;
    this.data = null;
    this.season = opts.season != null ? opts.season : null;
    this.view = 'list';
    this.returnFocus = opts.returnFocus || document.activeElement;
    this.build();
  }

  Sheet.prototype.build = function () {
    var self = this;
    this.overlay = el('div', 'ts-overlay');
    this.overlay.setAttribute('role', 'dialog');
    this.overlay.setAttribute('aria-modal', 'true');
    this.overlay.setAttribute('aria-labelledby', 'ts-title');
    this.panel = el('div', 'ts-sheet');
    var head = el('div', 'ts-head');
    (function (panel) {
      var startY = null;
      var dy = 0;
      head.addEventListener('pointerdown', function (e) {
        if (e.target && e.target.closest && e.target.closest('button')) { return; }
        startY = e.clientY;
        dy = 0;
        panel.style.transition = 'none';
        if (head.setPointerCapture) { try { head.setPointerCapture(e.pointerId); } catch (err) {} }
      });
      head.addEventListener('pointermove', function (e) {
        if (startY === null) { return; }
        dy = Math.max(0, e.clientY - startY);
        panel.style.transform = 'translate3d(0,' + dy + 'px,0)';
      });
      function finish() {
        if (startY === null) { return; }
        var dismiss = dy > 100;
        startY = null;
        dy = 0;
        panel.style.transition = '';
        panel.style.transform = '';
        if (dismiss) { self.close(); }
      }
      head.addEventListener('pointerup', finish);
      head.addEventListener('pointercancel', finish);
    })(this.panel);
    this.backBtn = el('button', 'ts-icon-btn ts-back', '\u2039');
    this.backBtn.type = 'button';
    this.backBtn.setAttribute('aria-label', 'Back to trackers');
    this.backBtn.hidden = true;
    this.backBtn.addEventListener('click', function () { self.showList(); });
    var titles = el('div', 'ts-titles');
    this.titleEl = el('h2', 'ts-title', 'Tracking');
    this.titleEl.id = 'ts-title';
    this.subEl = el('p', 'ts-sub', this.opts.title || '');
    titles.appendChild(this.titleEl);
    titles.appendChild(this.subEl);
    var close = el('button', 'ts-icon-btn ts-close', '\u2715');
    close.type = 'button';
    close.setAttribute('aria-label', 'Close tracking');
    close.addEventListener('click', function () { self.close(); });
    head.appendChild(this.backBtn);
    head.appendChild(titles);
    head.appendChild(close);
    this.body = el('div', 'ts-body');
    this.status = el('p', 'ts-live');
    this.status.setAttribute('role', 'status');
    this.panel.appendChild(head);
    this.panel.appendChild(this.body);
    this.panel.appendChild(this.status);
    this.overlay.appendChild(this.panel);
    this.overlay.addEventListener('click', function (event) {
      if (event.target === self.overlay) { self.close(); }
    });
    this.onKey = function (event) { self.handleKey(event); };
    document.addEventListener('keydown', this.onKey, true);
    document.body.appendChild(this.overlay);
    requestAnimationFrame(function () { self.overlay.classList.add('is-open'); });
    close.focus();
  };

  Sheet.prototype.handleKey = function (event) {
    var back = event.key === 'Escape' || event.key === 'BrowserBack' || BACK_CODES[event.keyCode] ||
      (event.key === 'Backspace' && !/^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement || {}).tagName || ''));
    if (back) {
      event.preventDefault();
      event.stopPropagation();
      if (this.view === 'search') { this.showList(); } else { this.close(); }
      return;
    }
    var focusables = Array.prototype.slice.call(this.panel.querySelectorAll(
      'button:not([disabled]):not([hidden]), a[href], input:not([disabled]), select:not([disabled])'
    )).filter(function (node) { return node.getClientRects().length; });
    if (!focusables.length) { return; }
    var at = focusables.indexOf(document.activeElement);
    if (event.key === 'Tab') {
      event.preventDefault();
      event.stopPropagation();
      var step = event.shiftKey ? -1 : 1;
      focusables[(at + step + focusables.length) % focusables.length].focus();
      return;
    }
    // TV remotes move with arrows; keep them inside the sheet instead of the page behind it.
    var tag = (document.activeElement || {}).tagName || '';
    if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && tag !== 'SELECT') {
      event.preventDefault();
      event.stopPropagation();
      var next = event.key === 'ArrowDown' ? at + 1 : at - 1;
      if (next >= 0 && next < focusables.length) { focusables[next].focus(); }
    } else if ((event.key === 'ArrowLeft' || event.key === 'ArrowRight') && tag !== 'INPUT') {
      event.stopPropagation();
    }
  };

  Sheet.prototype.close = function () {
    document.removeEventListener('keydown', this.onKey, true);
    var overlay = this.overlay;
    overlay.classList.remove('is-open');
    setTimeout(function () { if (overlay.parentNode) { overlay.parentNode.removeChild(overlay); } }, 180);
    if (this.returnFocus && document.contains(this.returnFocus)) { this.returnFocus.focus(); }
    if (current === this) { current = null; }
  };

  Sheet.prototype.announce = function (text) {
    this.status.textContent = text || '';
    if (text && this.opts.toast) { this.opts.toast(text); }
  };

  Sheet.prototype.load = function (season) {
    var self = this;
    if (season !== undefined) { this.season = season; }
    this.view = 'list';
    this.backBtn.hidden = true;
    this.titleEl.textContent = 'Tracking';
    this.body.replaceChildren();
    skeletonRows(this.body, 2);
    var url = '/api/trackers/sheet?id=' + encodeURIComponent(this.opts.itemId);
    if (this.season !== null) { url += '&season=' + encodeURIComponent(String(this.season)); }
    return request(this.opts, 'GET', url)
      .then(function (data) { self.accept(data); })
      .catch(function (err) {
        self.body.replaceChildren(el('p', 'ts-error', err.message || 'Could not load trackers.'));
      });
  };

  Sheet.prototype.accept = function (data) {
    this.data = data;
    if (data.season !== undefined && data.season !== null) { this.season = data.season; }
    if (data.title) { this.subEl.textContent = data.title; }
    var note = summarizeApplied(data.applied);
    if (note) {
      this.announce(note);
      if (data.applied.marked && this.opts.onLocalChange) { this.opts.onLocalChange(); }
    }
    if (this.view === 'list') { this.renderList(); }
  };

  Sheet.prototype.renderSeasons = function () {
    var self = this;
    var seasons = (this.data && this.data.seasons) || [];
    if (seasons.length <= 1) { return null; }
    var bar = el('div', 'ts-seasons');
    bar.setAttribute('role', 'tablist');
    bar.setAttribute('aria-label', 'Select season');
    seasons.forEach(function (num) {
      var active = num === self.season;
      var chip = el('button', 'ts-season-chip' + (active ? ' is-active' : ''), seasonLabel(num));
      chip.type = 'button';
      chip.setAttribute('role', 'tab');
      chip.setAttribute('aria-selected', active ? 'true' : 'false');
      chip.addEventListener('click', function () {
        if (num === self.season) { return; }
        self.load(num);
      });
      bar.appendChild(chip);
    });
    return bar;
  };

  Sheet.prototype.renderList = function () {
    var self = this;
    var data = this.data || {};
    var rows = data.rows || [];
    this.body.replaceChildren();
    var seasonBar = this.renderSeasons();
    if (seasonBar) { this.body.appendChild(seasonBar); }
    if (!rows.length) {
      var empty = el('div', 'ts-empty');
      empty.appendChild(el('p', 'ts-empty-title', 'No tracker accounts connected'));
      empty.appendChild(el('p', 'ts-muted', 'Connect AniList, MyAnimeList or Trakt in User settings, then link this title here.'));
      var go = el('a', 'ts-btn ts-btn-primary', 'Connect trackers');
      go.href = '/user#trackers';
      empty.appendChild(go);
      this.body.appendChild(empty);
      return;
    }
    rows.forEach(function (row) { self.body.appendChild(self.renderRow(row)); });
    if (data.connectable && data.connectable.length) {
      var hint = el('p', 'ts-muted ts-hint');
      hint.appendChild(document.createTextNode('Also available: ' +
        data.connectable.map(function (c) { return c.name; }).join(', ') + ' \u2014 '));
      var link = el('a', '', 'connect in User settings');
      link.href = '/user#trackers';
      hint.appendChild(link);
      this.body.appendChild(hint);
    }
  };

  Sheet.prototype.renderRow = function (row) {
    var self = this;
    var card = el('section', 'ts-row');
    card.setAttribute('aria-label', row.name);
    var head = el('div', 'ts-row-head');
    var badge = el('span', 'ts-badge ts-badge-' + row.provider, BADGES[row.provider] || '?');
    badge.setAttribute('aria-hidden', 'true');
    head.appendChild(badge);
    var who = el('div', 'ts-row-who');
    who.appendChild(el('strong', '', row.name));
    if (row.account) { who.appendChild(el('span', 'ts-muted', '@' + row.account)); }
    head.appendChild(who);
    var multiSeason = this.data && this.data.seasons && this.data.seasons.length > 1;
    if (multiSeason) {
      var scopeText = row.scope === 'season' && this.season !== null
        ? seasonLabel(this.season)
        : 'All seasons';
      head.appendChild(el('span', 'ts-scope', scopeText));
    }
    card.appendChild(head);

    if (!row.link) {
      var add = el('button', 'ts-btn ts-btn-primary ts-add', '+ Add tracking');
      add.type = 'button';
      add.addEventListener('click', function () { self.showSearch(row); });
      card.appendChild(add);
      return card;
    }

    var entry = row.entry || {};
    var link = row.link;
    var main = el('div', 'ts-entry');
    main.appendChild(thumb(entry.poster_url || link.poster_url, entry.title || link.title));
    var info = el('div', 'ts-entry-info');
    var titleBtn = el('button', 'ts-entry-title', entry.title || link.title || ('#' + link.external_id));
    titleBtn.type = 'button';
    titleBtn.title = 'Change the linked title';
    titleBtn.addEventListener('click', function () { self.showSearch(row); });
    info.appendChild(titleBtn);
    var facts = [entry.format, entry.airing].filter(Boolean).join(' \u00b7 ');
    if (facts) { info.appendChild(el('p', 'ts-muted ts-facts', facts)); }
    main.appendChild(info);
    card.appendChild(main);

    if (row.error) {
      card.appendChild(el('p', 'ts-error', row.error));
    }
    if (!row.entry) { return card; }

    var editable = entry.editable || [];
    var grid = el('div', 'ts-fields');

    if (editable.indexOf('status') !== -1) {
      var statusSel = el('select', 'ts-select');
      statusSel.setAttribute('aria-label', row.name + ' status');
      if (!entry.on_list) { statusSel.appendChild(new Option('Not on list', '')); }
      Object.keys(STATUS_LABELS).forEach(function (key) {
        statusSel.appendChild(new Option(STATUS_LABELS[key], key));
      });
      statusSel.value = entry.on_list ? (entry.status || 'watching') : '';
      statusSel.addEventListener('change', function () {
        if (statusSel.value) { self.save(card, row, { status: statusSel.value }); }
      });
      grid.appendChild(this.field('Status', statusSel));
    } else if (entry.status) {
      grid.appendChild(this.field('Status', el('span', 'ts-value', STATUS_LABELS[entry.status] || entry.status)));
    }

    var total = entry.total ? String(entry.total) : '?';
    if (editable.indexOf('progress') !== -1) {
      var stepper = el('div', 'ts-stepper');
      var minus = el('button', 'ts-step', '\u2212');
      minus.type = 'button';
      minus.setAttribute('aria-label', 'One episode less');
      var count = el('span', 'ts-count', (entry.progress || 0) + ' / ' + total);
      var plus = el('button', 'ts-step', '+');
      plus.type = 'button';
      plus.setAttribute('aria-label', 'One episode more');
      var value = entry.progress || 0;
      var timer = null;
      var limit = entry.total || (this.data && this.data.max_episode) || (this.data && this.data.episodes) || 9999;
      var bump = function (delta) {
        value = Math.max(0, Math.min(limit, value + delta));
        count.textContent = value + ' / ' + total;
        clearTimeout(timer);
        // Waits for the viewer to stop tapping, then applies once everywhere.
        timer = setTimeout(function () { self.save(card, row, { progress: value }); }, 700);
      };
      minus.addEventListener('click', function () { bump(-1); });
      plus.addEventListener('click', function () { bump(1); });
      stepper.appendChild(minus);
      stepper.appendChild(count);
      stepper.appendChild(plus);
      grid.appendChild(this.field('Episodes', stepper));
    } else {
      grid.appendChild(this.field('Episodes', el('span', 'ts-value', (entry.progress || 0) + ' / ' + total)));
    }

    if (editable.indexOf('score') !== -1) {
      var max = entry.score_max || 10;
      var scoreCtl;
      if (max > 10) {
        scoreCtl = el('input', 'ts-input');
        scoreCtl.type = 'number';
        scoreCtl.min = '0';
        scoreCtl.max = String(max);
        scoreCtl.value = entry.score ? String(entry.score) : '';
      } else {
        scoreCtl = el('select', 'ts-select');
        scoreCtl.appendChild(new Option('\u2014', ''));
        scoreCtl.setAttribute('aria-label', row.name + ' score');
        scoreOptions(max, entry.score_step || 1).forEach(function (v) {
          scoreCtl.appendChild(new Option('\u2605 ' + v, String(v)));
        });
        scoreCtl.value = entry.score ? String(entry.score) : '';
      }
      scoreCtl.setAttribute('aria-label', row.name + ' score out of ' + max);
      scoreCtl.addEventListener('change', function () { self.save(card, row, { score: scoreCtl.value }); });
      grid.appendChild(this.field('Score', scoreCtl));
    }

    ['started', 'completed'].forEach(function (key) {
      if (editable.indexOf(key) === -1) { return; }
      var input = el('input', 'ts-input');
      input.type = 'date';
      input.value = entry[key] || '';
      input.setAttribute('aria-label', row.name + (key === 'started' ? ' start date' : ' finish date'));
      input.addEventListener('change', function () {
        var body = {};
        body[key] = input.value;
        self.save(card, row, body);
      });
      grid.appendChild(self.field(key === 'started' ? 'Started' : 'Finished', input));
    });
    card.appendChild(grid);

    var foot = el('div', 'ts-row-foot');
    if (entry.url) {
      var open = el('a', 'ts-link', 'Open on ' + row.name + ' \u2197');
      open.href = entry.url;
      open.target = '_blank';
      open.rel = 'noopener noreferrer';
      foot.appendChild(open);
    }
    var remove = el('button', 'ts-link ts-danger', 'Remove');
    remove.type = 'button';
    remove.addEventListener('click', function () { self.confirmRemove(card, row, foot); });
    foot.appendChild(remove);
    card.appendChild(foot);
    return card;
  };

  Sheet.prototype.field = function (label, control) {
    var wrap = el('label', 'ts-field');
    wrap.appendChild(el('span', 'ts-field-label', label));
    wrap.appendChild(control);
    return wrap;
  };

  Sheet.prototype.confirmRemove = function (card, row, foot) {
    var self = this;
    var box = el('div', 'ts-confirm');
    box.appendChild(el('p', '', 'Stop tracking this title with ' + row.name + '?'));
    var alsoRemote = null;
    if (row.provider !== 'trakt') {
      var label = el('label', 'ts-check');
      alsoRemote = el('input');
      alsoRemote.type = 'checkbox';
      label.appendChild(alsoRemote);
      label.appendChild(document.createTextNode(' Also remove it from my ' + row.name + ' list'));
      box.appendChild(label);
    }
    var actions = el('div', 'ts-actions');
    var cancel = el('button', 'ts-btn', 'Cancel');
    cancel.type = 'button';
    cancel.addEventListener('click', function () { box.replaceWith(foot); });
    var ok = el('button', 'ts-btn ts-btn-danger', 'Remove');
    ok.type = 'button';
    ok.addEventListener('click', function () {
      card.classList.add('is-busy');
      var body = {
        id: self.opts.itemId, provider: row.provider, delete_remote: !!(alsoRemote && alsoRemote.checked)
      };
      if (self.season !== null) { body.season = self.season; }
      request(self.opts, 'POST', '/api/trackers/unbind', body).then(function (data) {
        self.announce('Stopped tracking with ' + row.name);
        self.accept(data);
      }).catch(function (err) {
        card.classList.remove('is-busy');
        self.announce(err.message);
      });
    });
    actions.appendChild(cancel);
    actions.appendChild(ok);
    box.appendChild(actions);
    foot.replaceWith(box);
    ok.focus();
  };

  Sheet.prototype.save = function (card, row, body) {
    var self = this;
    body.id = this.opts.itemId;
    body.provider = row.provider;
    if (this.season !== null) { body.season = this.season; }
    card.classList.add('is-busy');
    return request(this.opts, 'POST', '/api/trackers/entry', body).then(function (data) {
      if (body.progress != null && self.opts.onLocalChange) { self.opts.onLocalChange(); }
      self.announce('Saved to ' + row.name);
      self.accept(data);
    }).catch(function (err) {
      card.classList.remove('is-busy');
      self.announce(err.message || 'Could not save');
    });
  };

  Sheet.prototype.showList = function () {
    this.view = 'list';
    this.backBtn.hidden = true;
    this.titleEl.textContent = 'Tracking';
    this.renderList();
    var first = this.body.querySelector('button, select, input, a');
    if (first) { first.focus(); }
  };

  Sheet.prototype.showSearch = function (row) {
    var self = this;
    this.view = 'search';
    this.backBtn.hidden = false;
    this.titleEl.textContent = 'Find on ' + row.name;
    this.body.replaceChildren();
    var form = el('form', 'ts-search');
    form.setAttribute('role', 'search');
    var input = el('input', 'ts-input ts-search-input');
    input.type = 'search';
    input.placeholder = 'Search ' + row.name;
    input.setAttribute('aria-label', 'Search ' + row.name);
    input.value = (row.link && row.link.title) || (this.data && this.data.search_query) || (this.data && this.data.title) || this.opts.title || '';
    var go = el('button', 'ts-btn ts-btn-primary', 'Search');
    go.type = 'submit';
    form.appendChild(input);
    form.appendChild(go);
    var results = el('div', 'ts-results');
    results.setAttribute('role', 'list');
    this.body.appendChild(form);
    this.body.appendChild(results);
    var token = 0;
    var run = function () {
      var q = input.value.trim();
      if (!q) { return; }
      var mine = ++token;
      results.replaceChildren();
      skeletonRows(results, 4, 'ts-skel-result');
      var kind = (self.data && self.data.kind) || self.opts.kind || 'movie';
      request(self.opts, 'GET', '/api/trackers/search?provider=' + encodeURIComponent(row.provider) +
        '&kind=' + encodeURIComponent(kind) + '&q=' + encodeURIComponent(q))
        .then(function (data) {
          if (mine !== token || self.view !== 'search') { return; }
          self.renderResults(results, row, data.results || []);
        })
        .catch(function (err) {
          if (mine !== token) { return; }
          results.replaceChildren(el('p', 'ts-error', err.message || 'Search failed'));
        });
    };
    form.addEventListener('submit', function (event) { event.preventDefault(); run(); });
    input.focus();
    run();
  };

  Sheet.prototype.renderResults = function (box, row, results) {
    var self = this;
    box.replaceChildren();
    if (!results.length) {
      box.appendChild(el('p', 'ts-muted ts-empty-results', 'No matches. Try the original or English title.'));
      return;
    }
    var linkedId = row.link ? String(row.link.external_id) : '';
    results.forEach(function (r) {
      var card = el('div', 'ts-result');
      card.setAttribute('role', 'listitem');
      if (String(r.external_id) === linkedId) { card.classList.add('is-current'); }
      card.appendChild(thumb(r.poster_url, r.title, 'ts-thumb-result'));
      var info = el('div', 'ts-result-info');
      info.appendChild(el('strong', 'ts-result-title', r.title || ('#' + r.external_id)));
      var line1 = [r.format, r.airing, r.episodes ? r.episodes + ' eps' : ''].filter(Boolean).join(' \u00b7 ');
      if (line1) { info.appendChild(el('p', 'ts-muted', line1)); }
      var dates = r.start_date ? (r.start_date + (r.end_date ? ' \u2192 ' + r.end_date : '')) : (r.year || '');
      var line2 = [dates, r.score ? '\u2605 ' + r.score : ''].filter(Boolean).join(' \u00b7 ');
      if (line2) { info.appendChild(el('p', 'ts-muted', line2)); }
      if (r.description) {
        var desc = el('p', 'ts-desc', r.description);
        info.appendChild(desc);
        var more = el('button', 'ts-link ts-more', 'More');
        more.type = 'button';
        more.addEventListener('click', function () {
          var open = desc.classList.toggle('is-open');
          more.textContent = open ? 'Less' : 'More';
        });
        info.appendChild(more);
      }
      var pick = el('button', 'ts-btn ts-btn-primary ts-pick', String(r.external_id) === linkedId ? 'Linked' : 'Track');
      pick.type = 'button';
      pick.disabled = String(r.external_id) === linkedId;
      pick.addEventListener('click', function () {
        pick.disabled = true;
        pick.textContent = 'Linking\u2026';
        card.classList.add('is-busy');
        var bindBody = {
          id: self.opts.itemId, provider: row.provider, external_id: r.external_id, title: r.title,
          year: r.year, poster_url: r.poster_url, episodes: r.episodes
        };
        if (self.season !== null) { bindBody.season = self.season; }
        request(self.opts, 'POST', '/api/trackers/bind', bindBody).then(function (data) {
          self.view = 'list';
          self.announce('Tracking with ' + row.name);
          self.accept(data);
          self.showList();
        }).catch(function (err) {
          pick.disabled = false;
          pick.textContent = 'Track';
          card.classList.remove('is-busy');
          self.announce(err.message || 'Could not link');
        });
      });
      card.appendChild(info);
      card.appendChild(pick);
      box.appendChild(card);
    });
  };

  // opts: { itemId, title, kind, profile?, toast?(text), onLocalChange?(), returnFocus? }
  function openTrackerSheet(opts) {
    ensureCss();
    if (current) { current.close(); }
    current = new Sheet(opts || {});
    current.load();
    return current;
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.openTrackerSheet = openTrackerSheet;
})();
