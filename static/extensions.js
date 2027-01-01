/* LiteJelly Extensions Hub client logic */
(function () {
  'use strict';

  var state = {
    sources: [],
    activeExt: '',
    mode: 'popular',
    page: 1,
    query: '',
    filters: {},
    view: 'sources',
    previousView: 'sources',
    browseLoaded: false,
    detail: null,
    detailItemId: '',
    detailToken: 0,
    detailPollTimer: null,
    trackerItemKey: '',
    trackerTitle: '',
    libraryKeys: {}
  };

  function $(id) { return document.getElementById(id); }

  // --- Shared header & segmented controls (delegates to static/ui-shell.js) ---
  function shell() { return (window.LiteJelly && window.LiteJelly.shell) || null; }

  function glide(host, instant) {
    var sh = shell();
    if (sh) sh.glidePill(host, null, instant);
  }

  function syncGliders(instant) {
    var sh = shell();
    if (sh) sh.syncGliders('.ext-seg', instant);
  }

  function initHeader() {
    var sh = shell();
    if (sh) {
      sh.initHeaderNav({ activeHref: '/extensions', segSelector: '.ext-seg' });
      sh.installSpatialNav('#ext-main');
    }
  }

  function clear(node) { window.LiteJelly.shell.clear(node); }

  function setText(node, value) { window.LiteJelly.shell.setText(node, value); }

  function showAlert(msg, action) {
    var box = $('ext-alert');
    if (!box) { return; }
    if (!msg) {
      box.hidden = true;
      box.classList.remove('has-action');
      clear(box);
      return;
    }
    clear(box);
    var text = document.createElement('span');
    text.textContent = String(msg);
    box.appendChild(text);
    if (action && action.label && typeof action.onClick === 'function') {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'ext-btn ext-alert-action';
      btn.textContent = action.label;
      btn.addEventListener('click', action.onClick);
      box.appendChild(btn);
      box.classList.add('has-action');
    } else {
      box.classList.remove('has-action');
    }
    box.classList.remove('is-info');
    box.hidden = false;
  }

  // A neutral, self-dismissing message (the alert box is styled for problems).
  function showNotice(msg) {
    showAlert(msg);
    var box = $('ext-alert');
    box.classList.add('is-info');
    clearTimeout(showNotice.timer);
    showNotice.timer = setTimeout(function () {
      if (box.classList.contains('is-info')) { box.hidden = true; }
    }, 5000);
  }

  function applyThemePrefs(prefs) {
    var sh = shell();
    if (sh) sh.applyTheme(prefs);
  }

  function apiGet(url) { return window.LiteJelly.shell.apiGet(url); }

  function apiPost(url, body) { return window.LiteJelly.shell.apiPost(url, body); }

  function showView(viewName) {
    state.view = viewName;
    $('ext-panel-sources').hidden = viewName !== 'sources';
    $('ext-panel-library').hidden = viewName !== 'library';
    $('ext-panel-search').hidden = viewName !== 'search';
    $('ext-panel-detail').hidden = viewName !== 'detail';
    // A title page has its own Back button and heading, so the hub header steps aside.
    document.querySelector('.ext-page-head').hidden = viewName === 'detail';

    $('ext-tab-sources').classList.toggle('active', viewName === 'sources');
    $('ext-tab-sources').setAttribute('aria-selected', viewName === 'sources' ? 'true' : 'false');
    $('ext-tab-library').classList.toggle('active', viewName === 'library');
    $('ext-tab-library').setAttribute('aria-selected', viewName === 'library' ? 'true' : 'false');
    $('ext-tab-search').classList.toggle('active', viewName === 'search');
    $('ext-tab-search').setAttribute('aria-selected', viewName === 'search' ? 'true' : 'false');
    syncGliders();
    resumeArt();
    if (viewName === 'sources' && !state.browseLoaded && state.activeExt) {
      loadBrowse();
    }
  }

  // --- Artwork queue -----------------------------------------------------
  // Artwork comes through the server's image proxy and browsers allow only about
  // 6 connections per host. A screenful of slow posters used to hold all of them,
  // so the next API call (opening a title) waited behind the images. Only a few
  // load at a time, and only once they are near the viewport.
  var ART_SLOTS = 3;
  var art = { queue: [], deferred: [], active: 0, observer: null };

  function startArt(job) {
    var img = job.img;
    var finished = false;
    var timer = null;
    function finish() {
      if (finished) { return; }
      finished = true;
      clearTimeout(timer);
      art.active--;
      pumpArt();
    }
    art.active++;
    img.addEventListener('load', finish);
    img.addEventListener('error', finish);
    timer = setTimeout(finish, 12000);
    img.src = job.url;
  }

  function pumpArt() {
    while (art.active < ART_SLOTS && art.queue.length) {
      var job = art.queue.shift();
      if (!job.img.parentNode || job.img.getAttribute('src')) { continue; }
      // Its view was hidden meanwhile; try again when a view is shown.
      if (!job.img.getClientRects().length) { art.deferred.push(job); continue; }
      startArt(job);
    }
  }

  function resumeArt() {
    var again = art.deferred;
    art.deferred = [];
    for (var i = 0; i < again.length; i++) { art.queue.push(again[i]); }
    pumpArt();
  }

  function queueArt(img, url) {
    var job = { img: img, url: url };
    if (!('IntersectionObserver' in window)) {
      art.queue.push(job);
      pumpArt();
      return;
    }
    if (!art.observer) {
      art.observer = new IntersectionObserver(function (entries) {
        for (var i = 0; i < entries.length; i++) {
          if (entries[i].isIntersecting) {
            art.observer.unobserve(entries[i].target);
            art.queue.push(entries[i].target.__artJob);
          }
        }
        pumpArt();
      }, { rootMargin: '400px 0px' });
    }
    img.__artJob = job;
    art.observer.observe(img);
  }

  // --- Title details: one fetch per click, warmed when a card is hovered ---
  var detailCache = {};

  function detailUrl(extId, itemId, refresh) {
    return '/api/extensions/details?ext=' + encodeURIComponent(extId) + '&item=' + encodeURIComponent(itemId) + (refresh ? '&refresh=1' : '');
  }

  function formatCacheAge(ts) {
    if (!ts) { return ''; }
    var diff = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (diff < 60) { return 'Updated just now'; }
    if (diff < 3600) { return 'Cached ' + Math.floor(diff / 60) + 'm ago'; }
    if (diff < 86400) { return 'Cached ' + Math.floor(diff / 3600) + 'h ago'; }
    return 'Cached ' + Math.floor(diff / 86400) + 'd ago';
  }

  function setRefreshBusy(busy, labelText) {
    var btn = $('ext-refresh-btn');
    var lbl = $('ext-refresh-label');
    if (btn) {
      btn.disabled = !!busy;
      btn.classList.toggle('is-refreshing', !!busy);
    }
    if (lbl) { setText(lbl, labelText || (busy ? 'Refreshing\u2026' : 'Refresh')); }
  }

  function stopDetailPoll() {
    if (state.detailPollTimer) {
      clearTimeout(state.detailPollTimer);
      state.detailPollTimer = null;
    }
  }

  function scheduleDetailPoll(extId, itemId, token, prevCachedAt, triesLeft) {
    stopDetailPoll();
    if (triesLeft <= 0) {
      var st = $('ext-cache-status');
      if (st && state.detail) { setText(st, formatCacheAge(state.detail.cached_at)); }
      return;
    }
    var delays = [1500, 2500, 4000, 5000];
    var waitMs = delays[Math.min(delays.length - 1, Math.max(0, 4 - triesLeft))];
    state.detailPollTimer = setTimeout(function () {
      state.detailPollTimer = null;
      if (token !== state.detailToken || state.view !== 'detail') { return; }
      apiGet(detailUrl(extId, itemId) + '&meta_only=1').then(function (res) {
        if (token !== state.detailToken || state.view !== 'detail' || !res.ok) { return; }
        var d = res.data || {};
        var doneMeta = d.meta_pending === false && state.detail && state.detail.meta_pending;
        var hasNewCache = d.cached_at && d.cached_at > prevCachedAt;
        if (hasNewCache || doneMeta) {
          apiGet(detailUrl(extId, itemId)).then(function (full) {
            if (token !== state.detailToken || state.view !== 'detail' || !full.ok) { return; }
            renderDetail(full.data || {}, extId, itemId);
          });
          return;
        }
        if (d.refreshing || d.meta_pending) {
          scheduleDetailPoll(extId, itemId, token, prevCachedAt, triesLeft - 1);
        } else {
          var statusEl = $('ext-cache-status');
          if (statusEl) {
            var age = formatCacheAge(d.cached_at);
            setText(statusEl, age);
            statusEl.hidden = !age;
          }
        }
      });
    }, waitMs);
  }

  function prefetchDetail(extId, itemId) {
    var key = extId + '\n' + itemId;
    var hit = detailCache[key];
    if (hit && Date.now() - hit.t < 20000) { return; }
    var p = apiGet(detailUrl(extId, itemId));
    detailCache[key] = { t: Date.now(), p: p };
    p.then(function (res) { if (!res.ok) { delete detailCache[key]; } }, function () { delete detailCache[key]; });
  }

  // One-shot: reopening a title later asks the server again, so progress is fresh.
  function takeDetail(extId, itemId) {
    var key = extId + '\n' + itemId;
    var hit = detailCache[key];
    delete detailCache[key];
    if (hit && Date.now() - hit.t < 20000) { return hit.p; }
    return apiGet(detailUrl(extId, itemId));
  }

  function applyCardInLibrary(card, inLib) {
    if (!card) { return; }
    card.classList.toggle('in-library', !!inLib);
    var posterBox = card.querySelector('.ext-card-poster');
    if (!posterBox) { return; }
    var existing = posterBox.querySelector('.ext-card-inlib');
    if (inLib) {
      if (!existing) {
        var badge = document.createElement('span');
        badge.className = 'ext-card-inlib';
        setText(badge, '\u2713 In library');
        posterBox.appendChild(badge);
      }
    } else if (existing && existing.parentNode) {
      existing.parentNode.removeChild(existing);
    }
  }

  function syncCardLibraryStates() {
    var grids = ['ext-browse-grid', 'ext-search-groups'];
    for (var g = 0; g < grids.length; g++) {
      var host = $(grids[g]);
      if (!host) { continue; }
      var cards = host.querySelectorAll('.ext-card[data-item-key]');
      for (var i = 0; i < cards.length; i++) {
        var key = cards[i].getAttribute('data-item-key');
        if (key) { applyCardInLibrary(cards[i], !!state.libraryKeys[key]); }
      }
    }
  }

  function makeCard(item, onSelect, onHint, opts) {
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ext-card';
    btn.setAttribute('role', 'listitem');
    if (item.item_key) { btn.setAttribute('data-item-key', item.item_key); }
    var isLibraryTab = !!(opts && opts.isLibraryTab);
    if (!isLibraryTab && item.item_key && item.in_library != null) {
      state.libraryKeys[item.item_key] = !!item.in_library;
    }

    var posterBox = document.createElement('div');
    posterBox.className = 'ext-card-poster';
    // A letter tile sits underneath, so a missing or broken poster never shows alt text.
    var ph = document.createElement('div');
    ph.className = 'ext-card-placeholder';
    setText(ph, (item.title || '?').charAt(0).toUpperCase());
    posterBox.appendChild(ph);
    if (item.poster_url) {
      var img = document.createElement('img');
      img.loading = 'lazy';
      img.alt = '';
      img.onerror = function () { if (img.parentNode) { img.parentNode.removeChild(img); } };
      posterBox.appendChild(img);
      queueArt(img, item.poster_url);
    }
    var watchedCount = Number(item.watched_count || 0);
    var totalEps = Number(item.total_episodes || 0);
    if (totalEps > 0 && watchedCount > 0) {
      var pWrap = document.createElement('div');
      pWrap.className = 'card-progress';
      var pFill = document.createElement('span');
      pFill.className = 'card-progress-fill';
      pFill.style.width = (Math.min(1, watchedCount / totalEps) * 100).toFixed(1) + '%';
      pWrap.appendChild(pFill);
      posterBox.appendChild(pWrap);
      if (watchedCount >= totalEps) {
        var wBadge = document.createElement('span');
        wBadge.className = 'card-status';
        setText(wBadge, '\u2713 Watched');
        posterBox.appendChild(wBadge);
      }
    }
    if (!isLibraryTab && (item.in_library || (item.item_key && state.libraryKeys[item.item_key]))) {
      btn.classList.add('in-library');
      var inLibBadge = document.createElement('span');
      inLibBadge.className = 'ext-card-inlib';
      setText(inLibBadge, '\u2713 In library');
      posterBox.appendChild(inLibBadge);
    }

    var body = document.createElement('div');
    body.className = 'ext-card-body';
    var title = document.createElement('div');
    title.className = 'ext-card-title';
    setText(title, item.title || '');
    body.appendChild(title);

    var subParts = [];
    if (totalEps > 0 && watchedCount > 0) {
      subParts.push(watchedCount + '/' + totalEps + ' watched');
    } else if (totalEps > 0) {
      subParts.push(totalEps + (totalEps === 1 ? ' ep' : ' eps'));
    }
    if (item.year) { subParts.push(String(item.year)); }
    if (item.media_type) { subParts.push(String(item.media_type)); }
    if (subParts.length) {
      var sub = document.createElement('div');
      sub.className = 'ext-card-sub';
      setText(sub, subParts.join(' · '));
      body.appendChild(sub);
    }

    btn.appendChild(posterBox);
    btn.appendChild(body);
    btn.addEventListener('click', onSelect);
    if (onHint) {
      var hintTimer = null;
      var arm = function (delay) {
        clearTimeout(hintTimer);
        hintTimer = setTimeout(onHint, delay);
      };
      var disarm = function () { clearTimeout(hintTimer); };
      btn.addEventListener('pointerenter', function () { arm(150); });
      btn.addEventListener('focus', function () { arm(150); });
      btn.addEventListener('touchstart', function () { arm(0); }, { passive: true });
      btn.addEventListener('pointerleave', disarm);
      btn.addEventListener('blur', disarm);
    }
    return btn;
  }

  function renderSourcePills() {
    var box = $('ext-source-pills');
    clear(box);
    if (!state.sources.length) {
      $('ext-source-empty').hidden = false;
      $('ext-browse-controls').hidden = true;
      $('ext-pager').hidden = true;
      clear($('ext-browse-grid'));
      return;
    }
    $('ext-source-empty').hidden = true;
    for (var i = 0; i < state.sources.length; i++) {
      (function (src) {
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'ext-chip' + (src.id === state.activeExt ? ' active' : '');
        btn.setAttribute('data-initial', (src.name || '?').charAt(0).toUpperCase());
        btn.setAttribute('aria-label', src.name || src.id);
        btn.setAttribute('aria-pressed', src.id === state.activeExt ? 'true' : 'false');
        setText(btn, src.name + (src.missing_dependencies && src.missing_dependencies.length ? ' (Deps missing)' : ''));
        var hl = src.health;
        if (hl && hl.status && hl.status !== 'unknown') {
          var dot = document.createElement('span');
          dot.className = 'ext-health-dot is-' + hl.status;
          dot.setAttribute('aria-hidden', 'true');
          btn.appendChild(dot);
          var tipParts = [hl.status === 'ok' ? 'Healthy' : (hl.status === 'down' ? 'Unreachable' : 'Degraded')];
          if (hl.avg_latency_ms > 0) { tipParts.push(Math.round(hl.avg_latency_ms) + ' ms avg'); }
          if (hl.errors > 0) { tipParts.push(hl.errors + (hl.errors === 1 ? ' error' : ' errors')); }
          if (hl.last_error) { tipParts.push(hl.last_error); }
          btn.title = tipParts.join(' \u00b7 ');
        }
        btn.addEventListener('click', function () {
          state.activeExt = src.id;
          state.mode = 'popular';
          state.page = 1;
          state.query = '';
          state.filters = {};
          $('ext-src-search-input').value = '';
          renderSourcePills();
          renderFilters();
          loadBrowse();
        });
        box.appendChild(btn);
      })(state.sources[i]);
    }
  }

  function currentSource() {
    for (var i = 0; i < state.sources.length; i++) {
      if (state.sources[i].id === state.activeExt) { return state.sources[i]; }
    }
    return null;
  }

  function renderFilters() {
    var src = currentSource();
    var box = $('ext-filters');
    clear(box);
    $('ext-browse-controls').hidden = !src;
    if (!src) { return; }

    $('ext-mode-latest').hidden = !src.supports_latest;
    $('ext-mode-popular').classList.toggle('active', state.mode === 'popular');
    $('ext-mode-latest').classList.toggle('active', state.mode === 'latest');
    syncGliders(true);

    var banner = $('ext-source-banner');
    if (src.missing_dependencies && src.missing_dependencies.length) {
      setText(banner, 'Requires optional package: ' + src.missing_dependencies.map(function (d) { return d.install_hint; }).join(', '));
      banner.hidden = false;
    } else if (src.load_error) {
      setText(banner, src.load_error);
      banner.hidden = false;
    } else {
      banner.hidden = true;
    }

    var flist = src.filters || [];
    for (var i = 0; i < flist.length; i++) {
      (function (f) {
        if (f.kind === 'select') {
          var sel = document.createElement('select');
          sel.setAttribute('aria-label', f.label || f.key);
          var opts = f.options || [];
          for (var j = 0; j < opts.length; j++) {
            var op = document.createElement('option');
            op.value = opts[j].value;
            setText(op, opts[j].label);
            sel.appendChild(op);
          }
          sel.value = state.filters[f.key] != null ? state.filters[f.key] : (f.default || '');
          sel.addEventListener('change', function () {
            state.filters[f.key] = sel.value;
            state.page = 1;
            loadBrowse();
          });
          box.appendChild(sel);
        }
      })(flist[i]);
    }
  }

  function loadBrowse() {
    var src = currentSource();
    if (!src) { return; }
    showAlert('');
    $('ext-mode-popular').classList.toggle('active', state.mode === 'popular');
    $('ext-mode-latest').classList.toggle('active', state.mode === 'latest');
    syncGliders();

    var qs = 'ext=' + encodeURIComponent(src.id) +
      '&mode=' + encodeURIComponent(state.mode) +
      '&page=' + encodeURIComponent(String(state.page)) +
      '&q=' + encodeURIComponent(state.query) +
      '&filters=' + encodeURIComponent(JSON.stringify(state.filters));
    apiGet('/api/extensions/browse?' + qs).then(function (res) {
      var grid = $('ext-browse-grid');
      clear(grid);
      if (!res.ok) {
        showAlert((res.data && res.data.error) || 'Could not load source.');
        $('ext-pager').hidden = true;
        return;
      }
      var items = (res.data && res.data.items) || [];
      state.browseLoaded = true;
      for (var i = 0; i < items.length; i++) {
        (function (item) {
          grid.appendChild(makeCard(item, function () {
            openDetail(src.id, item.id, 'sources', { preview: item });
          }, function () { prefetchDetail(src.id, item.id); }));
        })(items[i]);
      }
      if (!items.length) {
        var none = document.createElement('p');
        none.className = 'ext-muted';
        setText(none, 'No items returned.');
        grid.appendChild(none);
      }
      var hasNext = !!(res.data && res.data.has_next);
      $('ext-pager').hidden = !hasNext && state.page <= 1;
      $('ext-page-prev').disabled = state.page <= 1;
      $('ext-page-next').disabled = !hasNext;
      setText($('ext-page-label'), 'Page ' + state.page);
    });
  }

  function playEpisode(videoId) {
    var ret = '/extensions?ext=' + encodeURIComponent(state.detail ? state.detail.ext_id : state.activeExt);
    var itemRef = state.detailItemId || (state.detail && state.detail.anime ? state.detail.anime.id : '');
    if (itemRef) {
      ret += '&item=' + encodeURIComponent(itemRef);
    }
    window.location.href = '/?watch=' + encodeURIComponent(videoId) + '&return=' + encodeURIComponent(ret);
  }

  function exitDetailToPrevious() {
    stopDetailPoll();
    if (state.previousView === 'home') {
      window.location.href = '/';
      return;
    }
    var target = state.previousView === 'library' ? 'library' : (state.previousView === 'search' ? 'search' : 'sources');
    if (window.history && window.history.replaceState) {
      var cleanUrl = state.activeExt ? ('/extensions?ext=' + encodeURIComponent(state.activeExt)) : '/extensions';
      window.history.replaceState({ extView: target }, '', cleanUrl);
    }
    showView(target);
  }

  // The title page appears at once from what the card already knows; episodes and
  // the rest fill in when the details arrive.
  function showDetailShell(preview, itemId) {
    var p = preview || {};
    var panel = $('ext-panel-detail');
    panel.classList.add('is-loading');
    panel.classList.remove('lj-panel-enter');
    void panel.offsetWidth;
    panel.classList.add('lj-panel-enter');
    setText($('ext-detail-title'), p.title || 'Loading\u2026');
    var bits = [];
    if (p.year) { bits.push(String(p.year)); }
    if (p.media_type) { bits.push(String(p.media_type)); }
    setText($('ext-detail-meta'), bits.join(' \u00b7 '));
    setText($('ext-detail-desc'), '');
    var poster = $('ext-detail-poster');
    var backdrop = $('ext-detail-backdrop');
    poster.onerror = backdrop.onerror = function () { this.hidden = true; };
    poster.hidden = !p.poster_url;
    if (p.poster_url) { poster.src = p.poster_url; } else { poster.removeAttribute('src'); }
    backdrop.hidden = true;
    backdrop.removeAttribute('src');
    $('ext-play-btn').disabled = true;
    $('ext-fav-btn').disabled = true;
    $('ext-tracker-btn').disabled = true;
    if ($('ext-migrate-btn')) { $('ext-migrate-btn').disabled = false; }
    if ($('ext-mark-all-btn')) { $('ext-mark-all-btn').hidden = true; }
    setRefreshBusy(true, 'Refresh');
    var progWrap = $('ext-detail-progress-wrap');
    if (progWrap) { progWrap.hidden = true; }
    var cacheStatus = $('ext-cache-status');
    if (cacheStatus) { cacheStatus.hidden = true; setText(cacheStatus, ''); }
    var list = $('ext-episodes-list');
    clear(list);
    for (var k = 0; k < 4; k++) {
      var skel = document.createElement('div');
      skel.className = 'ext-ep-row ext-skel';
      skel.setAttribute('aria-hidden', 'true');
      list.appendChild(skel);
    }
    showView('detail');
    window.scrollTo(0, 0);
  }

  function renderDetail(data, extId, itemId) {
    state.detail = data;
    var anime = data.anime || {};
    state.trackerItemKey = data.item_key || '';
    state.trackerTitle = anime.title || '';
    $('ext-panel-detail').classList.remove('is-loading');
    $('ext-fav-btn').disabled = false;
    $('ext-tracker-btn').disabled = false;

    setText($('ext-detail-title'), anime.title || itemId);
    clear($('ext-detail-meta'));
    var metaParts = [];
    if (anime.rating != null && anime.rating > 0) {
      var rSpan = document.createElement('span');
      rSpan.className = 'meta-rating';
      setText(rSpan, '\u2605 ' + Number(anime.rating).toFixed(1));
      if (anime.meta_source) { rSpan.title = anime.meta_source; }
      $('ext-detail-meta').appendChild(rSpan);
    }
    if (anime.year) { metaParts.push(String(anime.year)); }
    if (anime.status) { metaParts.push(anime.status); }
    if (anime.genres && anime.genres.length) { metaParts.push(anime.genres.join(', ')); }
    if (metaParts.length) {
      var prefix = $('ext-detail-meta').childNodes.length ? ' \u00b7 ' : '';
      $('ext-detail-meta').appendChild(document.createTextNode(prefix + metaParts.join(' \u00b7 ')));
    } else if (!$('ext-detail-meta').childNodes.length && data.meta_pending) {
      var loadingPill = document.createElement('span');
      loadingPill.className = 'meta-loading-pill';
      setText(loadingPill, 'Loading rating\u2026');
      $('ext-detail-meta').appendChild(loadingPill);
    } else if (!$('ext-detail-meta').childNodes.length && data.online_metadata === false) {
      setText($('ext-detail-meta'), 'Enable Online metadata in Admin \u2192 Library for ratings & episode descriptions');
    }
    setText($('ext-detail-desc'), anime.description || '');

    var poster = $('ext-detail-poster');
    var backdrop = $('ext-detail-backdrop');
    // Hide rather than show a broken-image icon when artwork fails to load.
    poster.onerror = backdrop.onerror = function () { this.hidden = true; };
    if (anime.poster_url && !poster.getAttribute('src')) { poster.src = anime.poster_url; poster.hidden = false; }
    var backdropUrl = anime.banner_url || anime.poster_url || '';
    backdrop.hidden = !backdropUrl;
    if (backdropUrl) { backdrop.src = backdropUrl; } else { backdrop.removeAttribute('src'); }

    var inLib = !!data.in_library;
    if (data.item_key) { state.libraryKeys[data.item_key] = inLib; }
    setText($('ext-fav-btn'), inLib ? '\u2713 In library' : '+ Add to library');
    $('ext-fav-btn').classList.toggle('primary', inLib);
    setRefreshBusy(false, 'Refresh');

    var eps = data.episodes || [];
    var watchedCount = 0;
    for (var wc = 0; wc < eps.length; wc++) {
      if (eps[wc].progress && eps[wc].progress.finished) { watchedCount++; }
    }
    var totalEps = data.total_episodes != null ? Number(data.total_episodes) : eps.length;
    var markAllBtn = $('ext-mark-all-btn');
    if (markAllBtn) {
      markAllBtn.hidden = eps.length === 0;
      markAllBtn.disabled = false;
      var allWatched = eps.length > 0 && watchedCount >= eps.length;
      setText(markAllBtn, allWatched ? 'Mark all unwatched' : 'Mark all watched');
    }
    var progWrap = $('ext-detail-progress-wrap');
    if (progWrap) {
      if (window.LiteJelly && window.LiteJelly.seriesUi) {
        window.LiteJelly.seriesUi.updateSeriesProgressWrap(progWrap, watchedCount, totalEps);
      } else if (totalEps > 0) {
        setText($('ext-detail-progress-text'), watchedCount + ' / ' + totalEps + ' watched');
        $('ext-detail-progress-fill').style.width = (Math.min(1, watchedCount / totalEps) * 100).toFixed(1) + '%';
        progWrap.hidden = false;
      } else {
        progWrap.hidden = true;
      }
    }
    var cacheStatus = $('ext-cache-status');
    if (cacheStatus) {
      var statusText = data.refreshing ? 'Refreshing\u2026' : formatCacheAge(data.cached_at);
      setText(cacheStatus, statusText);
      cacheStatus.hidden = !statusText;
    }

    var epList = $('ext-episodes-list');
    clear(epList);
    // Pick the episode to resume or play next, matching local series behaviour.
    var latestIdx = -1;
    var latestTs = 0;
    for (var li = 0; li < eps.length; li++) {
      var lp = eps[li].progress || null;
      if (lp && (lp.finished || lp.position > 0) && (lp.updated_at || 0) >= latestTs) {
        latestTs = lp.updated_at || 0;
        latestIdx = li;
      }
    }
    var nextEp = eps.length ? eps[0] : null;
    var nextResume = false;
    if (latestIdx !== -1) {
      var latestProg = eps[latestIdx].progress || {};
      if (!latestProg.finished && latestProg.position > 0) {
        nextEp = eps[latestIdx];
        nextResume = true;
      } else {
        var foundAfter = null;
        for (var j = latestIdx + 1; j < eps.length; j++) {
          var ap = eps[j].progress || null;
          if (!ap || !ap.finished) { foundAfter = eps[j]; break; }
        }
        if (foundAfter) {
          nextEp = foundAfter;
          nextResume = !!(foundAfter.progress && foundAfter.progress.position > 0);
        } else {
          for (var k = 0; k < eps.length; k++) {
            var kp = eps[k].progress || null;
            if (!kp || !kp.finished) { nextEp = eps[k]; nextResume = !!(kp && kp.position > 0); break; }
          }
        }
      }
    }
    var nextToPlay = nextEp ? nextEp.video_id : '';
    var playLabel = nextEp
      ? (nextResume ? '\u25b6 Resume' : '\u25b6 Play') + (nextEp.episode_number ? ' Ep ' + nextEp.episode_number : '')
      : '\u25b6 Play';
    var uiShared = window.LiteJelly && window.LiteJelly.seriesUi;
    var pageSize = uiShared ? uiShared.EPISODE_PAGE_SIZE : 50;
    var epBrowser = $('ext-episode-browser') || epList.parentNode;
    var oldRange = epBrowser.querySelector('.episode-range-bar');
    if (oldRange && oldRange.parentNode) { oldRange.parentNode.removeChild(oldRange); }
    var startIdx = 0;
    var endIdx = eps.length;
    var hasRanges = !!(uiShared && eps.length > pageSize);
    if (epBrowser && epBrowser.classList) { epBrowser.classList.toggle('has-ranges', hasRanges); }
    if (hasRanges) {
      var pageKey = extId + '\n' + itemId;
      if (state.epPageKey !== pageKey) {
        state.epPageKey = pageKey;
        var nextPos = nextEp ? eps.indexOf(nextEp) : 0;
        state.epPage = nextPos >= 0 ? Math.floor(nextPos / pageSize) : 0;
      }
      var maxPages = Math.ceil(eps.length / pageSize);
      var curPage = Math.max(0, Math.min(maxPages - 1, state.epPage || 0));
      var rangeBar = uiShared.createEpisodeRangeBar(eps, curPage, function (nextPage) {
        state.epPage = nextPage;
        renderDetail(data, extId, itemId);
      }, function (ep) { return ep.episode_number; });
      if (rangeBar) { epBrowser.insertBefore(rangeBar, epList); }
      startIdx = curPage * pageSize;
      endIdx = Math.min(eps.length, startIdx + pageSize);
    }
    // Batched & paginated (50/page) so a 1,000+ episode show renders instantly.
    var frag = document.createDocumentFragment();
    for (var i = startIdx; i < endIdx; i++) {
      (function (ep) {
        var prog = ep.progress || null;
        var row = document.createElement('button');
        row.type = 'button';
        row.className = 'ext-ep-row';
        if (ep.thumbnail_url) {
          var thumb = document.createElement('img');
          thumb.className = 'ext-ep-thumb';
          thumb.alt = '';
          thumb.decoding = 'async';
          thumb.addEventListener('error', function () {
            if (this.parentNode) { this.parentNode.removeChild(this); }
          });
          row.appendChild(thumb);
          queueArt(thumb, ep.thumbnail_url);
        }
        var main = document.createElement('div');
        main.className = 'ext-ep-main';
        var et = document.createElement('div');
        et.className = 'ext-ep-title';
        setText(et, (ep.episode_number ? 'Ep ' + ep.episode_number + ' \u00b7 ' : '') + (ep.title || 'Episode'));
        main.appendChild(et);
        if (ep.description) {
          var edesc = document.createElement('div');
          edesc.className = 'ext-ep-desc';
          setText(edesc, ep.description);
          main.appendChild(edesc);
        }
        var seriesUi = window.LiteJelly && window.LiteJelly.seriesUi;
        if (prog && prog.position > 0 && !prog.finished) {
          var frac = prog.duration > 0 ? Math.min(0.99, prog.position / prog.duration) : 0;
          var pctVal = Math.round(frac * 100);
          var sub = document.createElement('div');
          sub.className = 'ext-ep-sub';
          setText(sub, pctVal > 0 ? pctVal + '% watched' : 'In progress');
          main.appendChild(sub);
          if (pctVal > 0 && seriesUi) {
            main.appendChild(seriesUi.createEpisodeProgressBar(frac, 'is-inline'));
          }
        }
        var isWatched = !!(prog && prog.finished);
        var tickBtn = document.createElement('button');
        tickBtn.type = 'button';
        if (seriesUi) {
          seriesUi.paintWatchedButton(tickBtn, prog, ep.title || ('Episode ' + (ep.episode_number || '')));
        } else {
          tickBtn.className = 'episode-watch';
        }
        tickBtn.addEventListener('click', function () {
          toggleEpisodeWatched(ep, !isWatched, tickBtn);
        });
        row.appendChild(main);
        row.addEventListener('click', function () {
          playEpisode(ep.video_id);
        });
        var wrap = document.createElement('div');
        wrap.className = 'ext-ep-row-wrap';
        wrap.appendChild(row);
        wrap.appendChild(tickBtn);
        frag.appendChild(wrap);
      })(eps[i]);
    }
    epList.appendChild(frag);
    if (!eps.length) {
      var none = document.createElement('p');
      none.className = 'ext-muted';
      setText(none, 'No episodes were found for this title.');
      epList.appendChild(none);
    }

    setText($('ext-play-btn'), playLabel);
    $('ext-play-btn').disabled = !nextToPlay;
    $('ext-play-btn').onclick = function () {
      if (nextToPlay) { playEpisode(nextToPlay); }
    };
  }

  function toggleEpisodeWatched(ep, nextFinished, btn) {
    if (!state.detail || !ep || !ep.video_id) { return; }
    if (btn) { btn.disabled = true; }
    var dur = Number((ep.progress && ep.progress.duration) || ep.duration || 0);
    apiPost('/api/progress', {
      id: ep.video_id,
      position: nextFinished ? dur : 0,
      duration: dur,
      finished: !!nextFinished
    }).then(function (res) {
      if (btn) { btn.disabled = false; }
      if (!res.ok) {
        showAlert((res.data && res.data.error) || 'Could not update episode progress.');
        return;
      }
      ep.progress = {
        position: res.data.position,
        duration: res.data.duration,
        finished: !!res.data.finished,
        updated_at: res.data.updated_at || Date.now() / 1000
      };
      delete detailCache[state.detail.ext_id + '\n' + state.detailItemId];
      renderDetail(state.detail, state.detail.ext_id, state.detailItemId);
    }, function () {
      if (btn) { btn.disabled = false; }
      showAlert('Could not reach the server.');
    });
  }

  function markAllEpisodes(finished) {
    var d = state.detail;
    var eps = (d && d.episodes) || [];
    if (!eps.length) { return; }
    var btn = $('ext-mark-all-btn');
    if (btn) { btn.disabled = true; }
    var items = [];
    for (var i = 0; i < eps.length; i++) {
      items.push({
        id: eps[i].video_id,
        duration: Number((eps[i].progress && eps[i].progress.duration) || eps[i].duration || 0)
      });
    }
    apiPost('/api/progress/bulk', { items: items, finished: !!finished }).then(function (res) {
      if (btn) { btn.disabled = false; }
      if (!res.ok) {
        showAlert((res.data && res.data.error) || 'Could not update episodes.');
        return;
      }
      var updatedSet = {};
      var updatedIds = (res.data && res.data.updated) || [];
      for (var u = 0; u < updatedIds.length; u++) { updatedSet[updatedIds[u]] = true; }
      var nowSec = Date.now() / 1000;
      for (var j = 0; j < eps.length; j++) {
        if (!updatedSet[eps[j].video_id]) { continue; }
        var dur = Number((eps[j].progress && eps[j].progress.duration) || eps[j].duration || 0);
        eps[j].progress = {
          position: finished ? dur : 0,
          duration: dur,
          finished: !!finished,
          updated_at: nowSec
        };
      }
      delete detailCache[d.ext_id + '\n' + state.detailItemId];
      renderDetail(d, d.ext_id, state.detailItemId);
      showNotice(finished ? 'Marked all episodes watched.' : 'Marked all episodes unwatched.');
    }, function () {
      if (btn) { btn.disabled = false; }
      showAlert('Could not reach the server.');
    });
  }

  function openDetail(extId, itemId, returnView, opts) {
    opts = opts || {};
    stopDetailPoll();
    state.previousView = returnView || (state.view === 'detail' ? state.previousView : state.view);
    state.detailItemId = itemId;
    if (!opts.keepAlert) { showAlert(''); }
    var token = ++state.detailToken;

    var pushed = false;
    if (window.history && !opts.skipHistory) {
      var detailPath = '/extensions?ext=' + encodeURIComponent(extId) + '&item=' + encodeURIComponent(itemId);
      var hState = { extView: 'detail', extId: extId, itemId: itemId, previousView: state.previousView };
      if (window.history.state && window.history.state.extView === 'detail' && window.history.replaceState) {
        window.history.replaceState(hState, '', detailPath);
      } else if (window.history.pushState) {
        window.history.pushState(hState, '', detailPath);
        pushed = true;
      }
    }
    showDetailShell(opts.preview, itemId);

    function fail(message) {
      if (token !== state.detailToken) { return; }
      var previewTitle = (opts.preview && opts.preview.title) || '';
      showAlert(message, {
        label: 'Migrate this title',
        onClick: function () { openMigrateModal(extId, itemId, previewTitle); }
      });
      var back = state.previousView || 'sources';
      if (pushed && window.history.replaceState) { window.history.replaceState({ extView: back }, '', '/extensions'); }
      showView(back);
    }

    takeDetail(extId, itemId).then(function (res) {
      // A newer click, or Back, happened while this was loading.
      if (token !== state.detailToken || state.view !== 'detail') { return; }
      if (!res.ok) {
        fail((res.data && res.data.error) || 'Failed to load item details.');
        return;
      }
      var detailData = res.data || {};
      renderDetail(detailData, extId, itemId);
      if ((detailData.cached && detailData.refreshing) || detailData.meta_pending) {
        scheduleDetailPoll(extId, itemId, token, detailData.cached_at || 0, 5);
      }
      autoTrackerSync(detailData.item_key);
    }, function () {
      fail('Could not reach the server.');
    });
  }

  function loadLibrary() {
    apiGet('/api/extensions/library').then(function (res) {
      if (!res.ok) { return; }
      var data = res.data || {};
      var recent = data.recent || [];
      var items = data.items || [];

      var recentWrap = $('ext-recent-wrap');
      var recentList = $('ext-recent-list');
      clear(recentList);
      recentWrap.hidden = recent.length === 0;
      for (var i = 0; i < recent.length; i++) {
        (function (r) {
          var row = document.createElement('button');
          row.type = 'button';
          row.className = 'ext-ep-row';
          var main = document.createElement('div');
          main.className = 'ext-ep-main';
          var t = document.createElement('div');
          t.className = 'ext-ep-title';
          setText(t, (r.series_title ? r.series_title + ' · ' : '') + (r.title || r.video_id));
          main.appendChild(t);
          var sub = document.createElement('div');
          sub.className = 'ext-ep-sub';
          var started = r.position > 0;
          var watched = Number(r.watched_count || 0);
          var total = Number(r.total_episodes || 0);
          var subText = '';
          if (r.is_next_up && !started) {
            subText = total > 0 ? 'Up next \u00b7 ' + watched + '/' + total + ' watched' : 'Up next';
          } else {
            subText = r.finished ? 'Watched' : Math.floor(r.position || 0) + 's watched';
            if (total > 0) { subText += ' \u00b7 ' + watched + '/' + total + ' watched'; }
          }
          setText(sub, subText);
          main.appendChild(sub);
          var pct = (started && r.duration > 0) ? Math.min(1, r.position / r.duration) : 0;
          if (pct > 0.01) {
            var bar = document.createElement('div');
            bar.className = 'ext-recent-progress';
            var fill = document.createElement('span');
            fill.style.width = (pct * 100).toFixed(1) + '%';
            bar.appendChild(fill);
            main.appendChild(bar);
          }
          row.appendChild(main);
          row.addEventListener('click', function () { playEpisode(r.video_id); });
          recentList.appendChild(row);
        })(recent[i]);
      }

      var favGrid = $('ext-fav-grid');
      clear(favGrid);
      $('ext-fav-empty').hidden = items.length > 0;
      for (var j = 0; j < items.length; j++) {
        (function (fav) {
          if (fav.item_key) { state.libraryKeys[fav.item_key] = true; }
          favGrid.appendChild(makeCard(fav, function () {
            openDetail(fav.ext_id, fav.item_id, 'library', { preview: fav });
          }, null, { isLibraryTab: true }));
        })(items[j]);
      }
    });
  }

  function runGlobalSearch(q) {
    if (!q) { return; }
    showAlert('');
    $('ext-tab-search').hidden = false;
    setText($('ext-search-heading'), 'Search: "' + q + '"');
    showView('search');
    apiGet('/api/extensions/global-search?q=' + encodeURIComponent(q)).then(function (res) {
      var container = $('ext-search-groups');
      clear(container);
      var groups = (res.data && res.data.results) || [];
      if (!groups.length) {
        var empty = document.createElement('p');
        empty.className = 'ext-muted';
        setText(empty, 'No permitted sources could be searched.');
        container.appendChild(empty);
        return;
      }
      for (var i = 0; i < groups.length; i++) {
        (function (grp) {
          var h = document.createElement('h3');
          setText(h, grp.ext_name + ' (' + grp.items.length + ')');
          container.appendChild(h);
          if (grp.error) {
            var err = document.createElement('div');
            err.className = 'ext-warn';
            setText(err, grp.error);
            container.appendChild(err);
            return;
          }
          var grid = document.createElement('div');
          grid.className = 'ext-grid';
          for (var j = 0; j < grp.items.length; j++) {
            (function (item) {
              grid.appendChild(makeCard(item, function () {
                openDetail(grp.ext_id, item.id, 'search', { preview: item });
              }));
            })(grp.items[j]);
          }
          container.appendChild(grid);
        })(groups[i]);
      }
    });
  }

  var trackerReturnFocus = null;

  // --- Trackers: the shared tracker sheet (tracker-sheet.js), loaded on first use ---
  var trackerSheetP = null;
  function loadTrackerSheet() {
    trackerSheetP = trackerSheetP || new Promise(function (resolve, reject) {
      var script = document.createElement('script');
      script.src = '/static/tracker-sheet.js';
      script.onload = function () { resolve(window.LiteJelly.openTrackerSheet); };
      script.onerror = function () { trackerSheetP = null; reject(new Error('Could not load trackers')); };
      document.head.appendChild(script);
    });
    return trackerSheetP;
  }

  // Re-reads the open title so watched ticks follow tracker syncs.
  function refreshDetail() {
    var d = state.detail;
    if (!d || state.view !== 'detail') { return; }
    var extId = d.ext_id;
    var itemId = state.detailItemId;
    apiGet(detailUrl(extId, itemId)).then(function (res) {
      if (res.ok && state.view === 'detail' && state.detailItemId === itemId) { renderDetail(res.data || {}, extId, itemId); }
    });
  }

  function refreshDetailManual() {
    var d = state.detail;
    var extId = d ? d.ext_id : state.activeExt;
    var itemId = state.detailItemId;
    if (!extId || !itemId) { return; }
    stopDetailPoll();
    var token = state.detailToken;
    showAlert('');
    setRefreshBusy(true, 'Refreshing\u2026');
    var cacheStatus = $('ext-cache-status');
    if (cacheStatus) { setText(cacheStatus, 'Refreshing\u2026'); cacheStatus.hidden = false; }
    apiGet(detailUrl(extId, itemId, true)).then(function (res) {
      if (token !== state.detailToken || state.view !== 'detail') { return; }
      setRefreshBusy(false, 'Refresh');
      if (!res.ok) {
        showAlert((res.data && res.data.error) || 'Failed to refresh episodes.');
        if (cacheStatus && state.detail) {
          var prevAge = formatCacheAge(state.detail.cached_at);
          setText(cacheStatus, prevAge);
          cacheStatus.hidden = !prevAge;
        }
        return;
      }
      renderDetail(res.data || {}, extId, itemId);
      showNotice('Episodes refreshed.');
    }, function () {
      if (token !== state.detailToken || state.view !== 'detail') { return; }
      setRefreshBusy(false, 'Refresh');
      showAlert('Could not reach the server.');
    });
  }

  var migrateCtx = null;
  var migrateReturnFocus = null;

  function closeMigrateModal() {
    var modal = $('ext-migrate-modal');
    if (modal) { modal.hidden = true; }
    migrateCtx = null;
    if (migrateReturnFocus && typeof migrateReturnFocus.focus === 'function') {
      try { migrateReturnFocus.focus(); } catch (err) {}
    }
    migrateReturnFocus = null;
  }

  function runMigrateSearch(q) {
    var statusEl = $('ext-migrate-status');
    var resultsEl = $('ext-migrate-results');
    clear(resultsEl);
    if (!q) {
      setText(statusEl, 'Enter a title to search across your extensions.');
      return;
    }
    setText(statusEl, 'Searching sources\u2026');
    apiGet('/api/extensions/global-search?q=' + encodeURIComponent(q)).then(function (res) {
      if (!migrateCtx) { return; }
      clear(resultsEl);
      if (!res.ok) {
        setText(statusEl, (res.data && res.data.error) || 'Search failed.');
        return;
      }
      var groups = (res.data && res.data.results) || [];
      var shown = 0;
      for (var i = 0; i < groups.length; i++) {
        var grp = groups[i];
        var items = grp.items || [];
        if (!items.length) { continue; }
        var heading = document.createElement('div');
        heading.className = 'ext-migrate-group-title';
        setText(heading, grp.ext_name || grp.ext_id);
        resultsEl.appendChild(heading);
        for (var j = 0; j < items.length; j++) {
          (function (g, item) {
            if (g.ext_id === migrateCtx.oldExtId && item.id === migrateCtx.oldItemId) { return; }
            shown++;
            var row = document.createElement('div');
            row.className = 'ext-migrate-row';
            var info = document.createElement('div');
            info.className = 'ext-migrate-row-info';
            var t = document.createElement('div');
            t.className = 'ext-migrate-row-title';
            setText(t, item.title || item.id);
            var sub = document.createElement('div');
            sub.className = 'ext-migrate-row-sub';
            var parts = [g.ext_name || g.ext_id];
            if (item.year) { parts.push(String(item.year)); }
            if (item.media_type) { parts.push(String(item.media_type)); }
            setText(sub, parts.join(' \u00b7 '));
            info.appendChild(t);
            info.appendChild(sub);
            var pickBtn = document.createElement('button');
            pickBtn.type = 'button';
            pickBtn.className = 'ext-btn primary';
            setText(pickBtn, 'Migrate here');
            pickBtn.addEventListener('click', function () {
              executeMigrate(g.ext_id, g.ext_name || g.ext_id, item, pickBtn);
            });
            row.appendChild(info);
            row.appendChild(pickBtn);
            resultsEl.appendChild(row);
          })(grp, items[j]);
        }
      }
      setText(statusEl, shown ? '' : 'No alternative matches found.');
    }, function () {
      if (migrateCtx) { setText(statusEl, 'Could not reach the server.'); }
    });
  }

  function executeMigrate(newExtId, newExtName, item, btn) {
    if (!migrateCtx) { return; }
    var msg = 'Migrate "' + (migrateCtx.title || migrateCtx.oldItemId) + '" to ' +
      newExtName + ' \u2014 "' + (item.title || item.id) + '"?\n' +
      'Your watch progress, library entry, and tracker links will move over.';
    if (!window.confirm(msg)) { return; }
    btn.disabled = true;
    setText($('ext-migrate-status'), 'Migrating\u2026');
    apiPost('/api/extensions/migrate', {
      old_ext_id: migrateCtx.oldExtId,
      old_item_id: migrateCtx.oldItemId,
      new_ext_id: newExtId,
      new_item_id: item.id
    }).then(function (res) {
      if (!res.ok) {
        btn.disabled = false;
        setText($('ext-migrate-status'), (res.data && res.data.error) || 'Migration failed.');
        return;
      }
      var data = res.data || {};
      if (data.old_key) { delete state.libraryKeys[data.old_key]; }
      if (data.new_key) { state.libraryKeys[data.new_key] = true; }
      detailCache = {};
      closeMigrateModal();
      syncCardLibraryStates();
      var summary = 'Migrated ' + (data.migrated_episodes || 0) + ' episode(s)';
      if (data.tracker_links_moved) { summary += ' and ' + data.tracker_links_moved + ' tracker link(s)'; }
      showNotice(summary + '.');
      state.activeExt = newExtId;
      openDetail(newExtId, data.new_item_id || item.id, state.previousView, { preview: item, keepAlert: true });
    }, function () {
      btn.disabled = false;
      setText($('ext-migrate-status'), 'Could not reach the server.');
    });
  }

  var settingsCtx = null;
  var settingsReturnFocus = null;

  function closeSettingsModal() {
    var modal = $('ext-settings-modal');
    if (modal) { modal.hidden = true; }
    settingsCtx = null;
    if (settingsReturnFocus && settingsReturnFocus.focus) {
      try { settingsReturnFocus.focus(); } catch (_err) { /* noop */ }
    }
    settingsReturnFocus = null;
  }

  function applySettingsForm(prefs, defaults) {
    var p = prefs || {};
    var d = defaults || {};
    $('ext-pref-server').value = p.server_id || '';
    $('ext-pref-audio').value = p.audio_type || '';
    $('ext-pref-quality').value = p.quality || '';
    $('ext-pref-direct').value = p.direct_play || '';
    setText($('ext-pref-server-hint'), d.server_id ? ('Default: ' + d.server_id) : 'Default: first available server');
    setText($('ext-pref-audio-hint'), d.audio_type ? ('Default: ' + d.audio_type.toUpperCase()) : 'Default: source default');
    setText($('ext-pref-quality-hint'), d.quality ? ('Default: ' + d.quality) : 'Default: Auto');
    var directLabel = d.direct_play === 'proxy' ? 'Always proxy' : (d.direct_play === 'direct' ? 'Prefer direct play' : 'Auto');
    setText($('ext-pref-direct-hint'), 'Default: ' + directLabel);
  }

  function openSettingsModal() {
    var src = currentSource();
    if (!src) { return; }
    settingsReturnFocus = document.activeElement;
    settingsCtx = { extId: src.id, extName: src.name || src.id };
    var modal = $('ext-settings-modal');
    if (!modal) { return; }
    setText($('ext-settings-title'), (src.name || src.id) + ' settings');
    setText($('ext-settings-status'), 'Loading\u2026');
    applySettingsForm({}, src.playback_defaults || {});
    modal.hidden = false;
    $('ext-pref-server').focus();
    apiGet('/api/extensions/preferences?ext=' + encodeURIComponent(src.id)).then(function (res) {
      if (!settingsCtx || settingsCtx.extId !== src.id) { return; }
      if (!res.ok) {
        setText($('ext-settings-status'), (res.data && res.data.error) || 'Could not load settings.');
        return;
      }
      var data = res.data || {};
      applySettingsForm(data.preferences, data.defaults || src.playback_defaults);
      setText($('ext-settings-status'), data.has_saved_prefs ? 'Custom overrides active' : 'Using extension defaults');
    }, function () {
      if (settingsCtx) { setText($('ext-settings-status'), 'Could not reach the server.'); }
    });
  }

  function saveSettingsModal(ev) {
    ev.preventDefault();
    if (!settingsCtx) { return; }
    var btn = $('ext-settings-save');
    btn.disabled = true;
    setText($('ext-settings-status'), 'Saving\u2026');
    apiPost('/api/extensions/preferences', {
      ext_id: settingsCtx.extId,
      server_id: ($('ext-pref-server').value || '').trim(),
      audio_type: $('ext-pref-audio').value || '',
      quality: $('ext-pref-quality').value || '',
      direct_play: $('ext-pref-direct').value || ''
    }).then(function (res) {
      btn.disabled = false;
      if (!res.ok) {
        setText($('ext-settings-status'), (res.data && res.data.error) || 'Could not save settings.');
        return;
      }
      var data = res.data || {};
      applySettingsForm(data.preferences, data.defaults);
      setText($('ext-settings-status'), data.has_saved_prefs ? 'Saved for your profile' : 'Using extension defaults');
    }, function () {
      btn.disabled = false;
      setText($('ext-settings-status'), 'Could not reach the server.');
    });
  }

  function resetSettingsModal() {
    if (!settingsCtx) { return; }
    var btn = $('ext-settings-reset');
    btn.disabled = true;
    setText($('ext-settings-status'), 'Resetting\u2026');
    apiPost('/api/extensions/preferences', {
      ext_id: settingsCtx.extId,
      reset: true
    }).then(function (res) {
      btn.disabled = false;
      if (!res.ok) {
        setText($('ext-settings-status'), (res.data && res.data.error) || 'Could not reset settings.');
        return;
      }
      var data = res.data || {};
      applySettingsForm(data.preferences, data.defaults);
      setText($('ext-settings-status'), 'Reset to extension defaults');
    }, function () {
      btn.disabled = false;
      setText($('ext-settings-status'), 'Could not reach the server.');
    });
  }

  function openMigrateModal(oldExtId, oldItemId, title) {
    if (!oldExtId || !oldItemId) { return; }
    migrateReturnFocus = document.activeElement;
    migrateCtx = { oldExtId: oldExtId, oldItemId: oldItemId, title: title || '' };
    var modal = $('ext-migrate-modal');
    if (!modal) { return; }
    var input = $('ext-migrate-input');
    input.value = title || '';
    modal.hidden = false;
    input.focus();
    runMigrateSearch(input.value.trim());
  }

  function openTrackerModal() {
    if (!state.trackerItemKey) { return; }
    var returnFocus = $('ext-tracker-btn');
    loadTrackerSheet().then(function (open) {
      open({
        itemId: state.trackerItemKey,
        title: state.trackerTitle,
        kind: 'anime',
        returnFocus: returnFocus,
        onLocalChange: refreshDetail
      });
    }, function (err) { showAlert(err.message); });
  }

  // Opening a title quietly syncs linked trackers; the server rate-limits remote calls.
  function autoTrackerSync(itemKey) {
    if (!itemKey) { return; }
    apiGet('/api/trackers/sheet?auto=1&id=' + encodeURIComponent(itemKey)).then(function (res) {
      var applied = res.ok && res.data && res.data.applied;
      if (!applied || !applied.marked) { return; }
      showNotice('Marked ' + applied.marked + ' watched from ' + (applied.from || []).join(' & '));
      refreshDetail();
    });
  }

  function init() {
    apiGet('/api/config').then(function (cres) {
      var cfg = (cres && cres.data) || {};
      if ($('nav-music')) { $('nav-music').hidden = !cfg.has_music; }
      if ($('nav-books')) { $('nav-books').hidden = !cfg.has_books; }
      syncGliders(true);
    }).catch(function () {});
    apiGet('/api/auth/session').then(function (sres) {
      var d = (sres && sres.data) || {};
      applyThemePrefs(d.preferences);
      if (d.auth_required && !d.authenticated) {
        $('ext-gate').hidden = false;
        return;
      }
      $('ext-main').hidden = false;
      syncGliders(true);
      if (d.user) {
        var who = d.user.display_name || d.user.username || '';
        setText($('ext-who-name'), who);
        setText($('ext-who-avatar'), who.charAt(0).toUpperCase());
        $('ext-who').title = 'User menu for @' + d.user.username;
        $('ext-who').hidden = false;
        if (d.user.role === 'admin') { $('ext-admin-link').hidden = false; }
        if (window.LiteJelly && window.LiteJelly.shell && window.LiteJelly.shell.mountUserMenu) {
          window.LiteJelly.shell.mountUserMenu({ anchor: $('ext-who'), user: d.user, isAdmin: d.user.role === 'admin' });
        }
      }
      apiGet('/api/extensions').then(function (eres) {
        if (!eres.ok) {
          showAlert((eres.data && eres.data.error) || 'Extensions unavailable.');
          return;
        }
        var playErr = '';
        try {
          playErr = sessionStorage.getItem('lj_ext_err') || '';
          if (playErr) { sessionStorage.removeItem('lj_ext_err'); }
        } catch (e) {}
        if (playErr) { showAlert('Playback failed: ' + playErr); }
        state.sources = (eres.data && eres.data.sources) || [];
        var params = new URLSearchParams(window.location.search);
        var qExt = params.get('ext') || '';
        var qItem = params.get('item') || '';
        var qFrom = params.get('from') || '';
        if (qExt) { state.activeExt = qExt; }
        else if (state.sources.length) { state.activeExt = state.sources[0].id; }

        renderSourcePills();
        renderFilters();
        if (qExt && qItem) {
          openDetail(qExt, qItem, qFrom === 'home' ? 'home' : 'sources', { skipHistory: true, keepAlert: !!playErr });
        } else if (state.activeExt) {
          loadBrowse();
        }
      });
    });

    window.addEventListener('popstate', function (ev) {
      var st = ev.state || {};
      if (st.extView === 'detail' && st.extId && st.itemId) {
        openDetail(st.extId, st.itemId, st.previousView || 'sources', { skipHistory: true });
      } else {
        var target = st.extView === 'library' ? 'library' : (st.extView === 'search' ? 'search' : 'sources');
        showView(target);
      }
    });

    $('ext-tab-sources').addEventListener('click', function () { showView('sources'); });
    $('ext-tab-library').addEventListener('click', function () { showView('library'); loadLibrary(); });
    $('ext-tab-search').addEventListener('click', function () { showView('search'); });

    $('ext-mode-popular').addEventListener('click', function () {
      state.mode = 'popular';
      state.page = 1;
      state.query = '';
      loadBrowse();
    });
    $('ext-mode-latest').addEventListener('click', function () {
      state.mode = 'latest';
      state.page = 1;
      state.query = '';
      loadBrowse();
    });
    $('ext-src-search-form').addEventListener('submit', function (ev) {
      ev.preventDefault();
      state.query = ($('ext-src-search-input').value || '').trim();
      state.mode = state.query ? 'search' : 'popular';
      state.page = 1;
      loadBrowse();
    });
    $('ext-page-prev').addEventListener('click', function () {
      if (state.page > 1) { state.page--; loadBrowse(); }
    });
    $('ext-page-next').addEventListener('click', function () {
      state.page++;
      loadBrowse();
    });
    $('ext-global-form').addEventListener('submit', function (ev) {
      ev.preventDefault();
      runGlobalSearch(($('ext-global-input').value || '').trim());
    });
    $('ext-detail-back').addEventListener('click', function () {
      if (window.history && window.history.state && window.history.state.extView === 'detail') {
        window.history.back();
        return;
      }
      exitDetailToPrevious();
    });
    $('ext-fav-btn').addEventListener('click', function () {
      if (!state.detail || !state.detail.anime) { return; }
      var remove = !!state.detail.in_library;
      var saveItemId = state.detailItemId || state.detail.anime.id;
      var extId = state.detail.ext_id;
      apiPost('/api/extensions/library', {
        action: remove ? 'remove' : 'add',
        ext_id: extId,
        item_id: saveItemId,
        title: state.detail.anime.title || '',
        poster_url: state.detail.anime.poster_url || '',
        media_type: state.detail.anime.media_type || 'anime'
      }).then(function (res) {
        if (!res.ok) { return; }
        delete detailCache[extId + '\n' + saveItemId];
        var nextInLib = !!res.data.in_library;
        state.detail.in_library = nextInLib;
        if (state.detail.item_key) { state.libraryKeys[state.detail.item_key] = nextInLib; }
        setText($('ext-fav-btn'), nextInLib ? '\u2713 In library' : '+ Add to library');
        $('ext-fav-btn').classList.toggle('primary', nextInLib);
        syncCardLibraryStates();
      });
    });
    $('ext-tracker-btn').addEventListener('click', openTrackerModal);
    $('ext-refresh-btn').addEventListener('click', refreshDetailManual);
    if ($('ext-src-settings-btn')) {
      $('ext-src-settings-btn').addEventListener('click', openSettingsModal);
    }
    if ($('ext-settings-close')) {
      $('ext-settings-close').addEventListener('click', closeSettingsModal);
    }
    if ($('ext-settings-modal')) {
      $('ext-settings-modal').addEventListener('click', function (ev) {
        if (ev.target === $('ext-settings-modal')) { closeSettingsModal(); }
      });
    }
    if ($('ext-settings-form')) {
      $('ext-settings-form').addEventListener('submit', saveSettingsModal);
    }
    if ($('ext-settings-reset')) {
      $('ext-settings-reset').addEventListener('click', resetSettingsModal);
    }
    if ($('ext-migrate-btn')) {
      $('ext-migrate-btn').addEventListener('click', function () {
        var extId = (state.detail && state.detail.ext_id) || state.activeExt;
        var itemId = state.detailItemId || (state.detail && state.detail.anime ? state.detail.anime.id : '');
        var title = (state.detail && state.detail.anime && state.detail.anime.title) || '';
        openMigrateModal(extId, itemId, title);
      });
    }
    if ($('ext-migrate-close')) {
      $('ext-migrate-close').addEventListener('click', closeMigrateModal);
    }
    if ($('ext-migrate-modal')) {
      $('ext-migrate-modal').addEventListener('click', function (ev) {
        if (ev.target === $('ext-migrate-modal')) { closeMigrateModal(); }
      });
    }
    if ($('ext-migrate-form')) {
      $('ext-migrate-form').addEventListener('submit', function (ev) {
        ev.preventDefault();
        runMigrateSearch(($('ext-migrate-input').value || '').trim());
      });
    }
    document.addEventListener('keydown', function (ev) {
      var sModal = $('ext-settings-modal');
      var mModal = $('ext-migrate-modal');
      var modal = (sModal && !sModal.hidden) ? sModal : ((mModal && !mModal.hidden) ? mModal : null);
      if (!modal) { return; }
      if (ev.key === 'Escape') {
        if (modal === sModal) { closeSettingsModal(); } else { closeMigrateModal(); }
        return;
      }
      if (ev.key === 'Tab') {
        var nodes = modal.querySelectorAll('button:not(:disabled), input:not(:disabled), select:not(:disabled), a[href], [tabindex]:not([tabindex="-1"])');
        if (!nodes.length) { return; }
        var first = nodes[0];
        var last = nodes[nodes.length - 1];
        if (ev.shiftKey && document.activeElement === first) {
          ev.preventDefault();
          last.focus();
        } else if (!ev.shiftKey && document.activeElement === last) {
          ev.preventDefault();
          first.focus();
        }
      }
    });
    if ($('ext-mark-all-btn')) {
      $('ext-mark-all-btn').addEventListener('click', function () {
        var eps = (state.detail && state.detail.episodes) || [];
        var allWatched = eps.length > 0;
        for (var i = 0; i < eps.length; i++) {
          if (!(eps[i].progress && eps[i].progress.finished)) { allWatched = false; break; }
        }
        markAllEpisodes(!allWatched);
      });
    }
  }

  function start() {
    initHeader();
    init();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
