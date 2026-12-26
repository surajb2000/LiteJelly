/* LiteJelly Books & Comics hub and CBZ manga/comic reader (DOM APIs only). */
(function () {
  'use strict';

  var state = {
    items: [],
    series: [],
    continueReading: [],
    query: '',
    formatFilter: 'all',
    sortBy: 'recent',
    tab: 'all',
    activeSeries: '',
    book: null,
    page: 1,
    mode: 'single', // single | double | webtoon
    fit: 'screen', // screen | width | orig
    fontSize: 18,
    readerSurface: 'obsidian',
    epubLayout: 'auto',
    pendingFlip: '',
    epubLoadSeq: 0,
    pendingSpread: 'first',
    spreadIndex: 0,
    totalSpreads: 1,
    totalCols: 1,
    spreadStep: 0,
    coverOffset: false,
    bookmarks: [],
    toc: [],
    drawerTab: 'toc',
    searchHits: [],
    searchIdx: -1,
    direction: 'ltr' // ltr | rtl
  };
  var saveTimer = null;

  try {
    var savedFit = localStorage.getItem('litejelly_reader_fit');
    if (savedFit === 'screen' || savedFit === 'width' || savedFit === 'orig') { state.fit = savedFit; }
    var savedFs = parseInt(localStorage.getItem('litejelly_reader_fs') || '18', 10);
    if (savedFs >= 13 && savedFs <= 30) { state.fontSize = savedFs; }
    var savedSurf = localStorage.getItem('litejelly_reader_surface');
    if (savedSurf === 'obsidian' || savedSurf === 'daylight') { state.readerSurface = savedSurf; }
    var savedLayout = localStorage.getItem('litejelly_reader_layout');
    if (savedLayout === 'auto' || savedLayout === 'single' || savedLayout === 'spread') { state.epubLayout = savedLayout; }
    state.coverOffset = localStorage.getItem('litejelly_reader_cover_offset') === '1';
  } catch (e) {}

  function $(id) { return document.getElementById(id); }

  function clear(node) {
    var sh = shell();
    if (sh && sh.clear) { sh.clear(node); return; }
    while (node && node.firstChild) { node.removeChild(node.firstChild); }
  }

  function coverUrl(bookId) {
    return '/api/books/cover?id=' + encodeURIComponent(bookId) + '&w=360';
  }

  function pageUrl(bookId, pageNum) {
    return '/api/books/comic/page?id=' + encodeURIComponent(bookId) + '&page=' + encodeURIComponent(pageNum);
  }

  function shell() { return (window.LiteJelly && window.LiteJelly.shell) || null; }

  function glide(host, instant) {
    var sh = shell();
    if (sh) { sh.glidePill(host, null, instant); }
  }

  function syncGliders(instant) {
    var sh = shell();
    if (sh) { sh.syncGliders('.books-seg', instant); }
  }

  function initHeader() {
    var sh = shell();
    if (sh) {
      sh.initHeaderNav({ activeHref: '/books', segSelector: '.books-seg' });
      sh.installSpatialNav('#books-main');
    }
  }

  function applyTheme(prefs) {
    var sh = shell();
    if (sh) { sh.applyTheme(prefs); }
  }

  function matchesQuery(text) {
    if (!state.query) { return true; }
    return String(text || '').toLowerCase().indexOf(state.query) !== -1;
  }

  function buildCover(bookId, title, progress, format) {
    var box = document.createElement('div');
    box.className = 'book-cover';
    var img = document.createElement('img');
    img.src = coverUrl(bookId);
    img.alt = '';
    img.loading = 'lazy';
    img.onerror = function () {
      clear(box);
      box.appendChild(document.createTextNode((title || '?').charAt(0).toUpperCase()));
      if (format) {
        var fmt = document.createElement('span');
        fmt.className = 'book-fmt-badge';
        fmt.appendChild(document.createTextNode(String(format).toUpperCase()));
        box.appendChild(fmt);
      }
    };
    box.appendChild(img);
    if (format) {
      var fmtTag = document.createElement('span');
      fmtTag.className = 'book-fmt-badge';
      fmtTag.appendChild(document.createTextNode(String(format).toUpperCase()));
      box.appendChild(fmtTag);
    }
    if (progress && progress.finished) {
      var badge = document.createElement('span');
      badge.className = 'book-badge';
      badge.setAttribute('aria-label', 'Finished');
      badge.appendChild(document.createTextNode('\u2713'));
      box.appendChild(badge);
      var doneBar = document.createElement('div');
      doneBar.className = 'book-bar is-done';
      var doneFill = document.createElement('span');
      doneFill.style.width = '100%';
      doneBar.appendChild(doneFill);
      box.appendChild(doneBar);
    } else if (progress && progress.percent > 0) {
      var bar = document.createElement('div');
      bar.className = 'book-bar';
      var fill = document.createElement('span');
      fill.style.width = Math.min(100, Math.max(0, progress.percent)) + '%';
      bar.appendChild(fill);
      box.appendChild(bar);
    }
    return box;
  }

  function renderBookCard(book) {
    var card = document.createElement('button');
    card.type = 'button';
    card.className = 'book-card';
    card.setAttribute('role', 'listitem');
    card.appendChild(buildCover(book.id, book.title, book.progress, book.format));
    var title = document.createElement('div');
    title.className = 'book-title';
    title.appendChild(document.createTextNode(book.title));
    var sub = document.createElement('div');
    sub.className = 'book-sub';
    var prog = book.progress;
    if (book.format === 'pdf') {
      var pagesTxt = book.page_count > 1 ? ('PDF \u00b7 ' + book.page_count + ' pages') : 'PDF Document';
      sub.appendChild(document.createTextNode(prog && prog.finished ? 'Finished PDF' : pagesTxt));
    } else {
      var unit = book.format === 'epub' ? 'Ch' : 'Page';
      var unitSingle = book.format === 'epub' ? ' chapter' : ' page';
      var unitPlural = book.format === 'epub' ? ' chapters' : ' pages';
      sub.appendChild(document.createTextNode(
        prog && prog.page_number > 0
          ? (unit + ' ' + prog.page_number + ' / ' + book.page_count)
          : (book.page_count + (book.page_count === 1 ? unitSingle : unitPlural))
      ));
    }
    card.appendChild(title);
    card.appendChild(sub);
    card.addEventListener('click', function () { openReader(book); });
    return card;
  }

  function renderContinueCard(book) {
    var card = document.createElement('button');
    card.type = 'button';
    card.className = 'continue-card lj-specular-top';
    card.setAttribute('role', 'listitem');

    var thumb = document.createElement('div');
    thumb.className = 'continue-thumb lj-img-outline';
    var img = document.createElement('img');
    img.src = coverUrl(book.id);
    img.alt = '';
    img.loading = 'lazy';
    img.onerror = function () {
      clear(thumb);
      thumb.appendChild(document.createTextNode((book.title || '?').charAt(0).toUpperCase()));
    };
    thumb.appendChild(img);

    var body = document.createElement('div');
    body.className = 'continue-body';
    var fmt = document.createElement('span');
    fmt.className = 'continue-fmt';
    fmt.appendChild(document.createTextNode((book.format || 'book').toUpperCase()));
    var title = document.createElement('div');
    title.className = 'continue-title';
    title.appendChild(document.createTextNode(book.title));
    var series = document.createElement('div');
    series.className = 'continue-series';
    series.appendChild(document.createTextNode(book.series || book.author || ''));

    var prog = book.progress || {};
    var unit = book.format === 'epub' ? 'Ch' : 'Page';
    var pct = Math.min(100, Math.max(0, Math.round(prog.percent || 0)));
    var progTxt = document.createElement('div');
    progTxt.className = 'continue-prog-txt';
    progTxt.appendChild(document.createTextNode(
      book.format === 'pdf'
        ? ('PDF \u00b7 ' + pct + '%')
        : (unit + ' ' + (prog.page_number || 1) + ' / ' + book.page_count + ' \u00b7 ' + pct + '%')
    ));
    var bar = document.createElement('div');
    bar.className = 'continue-prog-bar';
    var fill = document.createElement('span');
    fill.style.width = pct + '%';
    bar.appendChild(fill);

    var cta = document.createElement('span');
    cta.className = 'continue-cta';
    cta.appendChild(document.createTextNode('Continue'));

    body.appendChild(fmt);
    body.appendChild(title);
    if (book.series || book.author) { body.appendChild(series); }
    body.appendChild(progTxt);
    body.appendChild(bar);
    body.appendChild(cta);
    card.appendChild(thumb);
    card.appendChild(body);
    card.addEventListener('click', function () { openReader(book); });
    return card;
  }

  function renderHub() {
    var cont = $('continue-grid');
    clear(cont);
    var showCont = state.tab === 'all' && state.continueReading.length > 0 && !state.query && !state.activeSeries && state.formatFilter === 'all';
    $('continue-section').hidden = !showCont;
    if (showCont) {
      if ($('continue-count')) {
        $('continue-count').textContent = state.continueReading.length + ' in progress';
      }
      state.continueReading.forEach(function (b) { cont.appendChild(renderContinueCard(b)); });
    }

    var banner = $('series-banner');
    if (banner) {
      banner.hidden = !state.activeSeries;
      if (state.activeSeries && $('series-banner-name')) {
        $('series-banner-name').textContent = state.activeSeries;
      }
    }

    var grid = $('books-grid');
    clear(grid);
    var filtered = state.items.filter(function (b) {
      if (state.activeSeries && b.series.toLowerCase() !== state.activeSeries.toLowerCase()) { return false; }
      if (state.formatFilter !== 'all' && String(b.format || '').toLowerCase() !== state.formatFilter) { return false; }
      return matchesQuery(b.title) || matchesQuery(b.series) || matchesQuery(b.author);
    }).slice();
    if (state.sortBy === 'title') {
      filtered.sort(function (a, b) { return String(a.title || '').localeCompare(String(b.title || ''), undefined, { sensitivity: 'base' }); });
    } else if (state.sortBy === 'progress') {
      filtered.sort(function (a, b) { return ((b.progress && b.progress.percent) || 0) - ((a.progress && a.progress.percent) || 0); });
    } else {
      filtered.sort(function (a, b) { return (b.mtime || 0) - (a.mtime || 0); });
    }
    filtered.forEach(function (b) { grid.appendChild(renderBookCard(b)); });

    var sGrid = $('series-grid');
    clear(sGrid);
    state.series.filter(function (s) { return matchesQuery(s.name); }).forEach(function (s) {
      var card = document.createElement('button');
      card.type = 'button';
      card.className = 'book-card';
      card.setAttribute('role', 'listitem');
      card.appendChild(buildCover(s.cover_book_id, s.name, null));
      var title = document.createElement('div');
      title.className = 'book-title';
      title.appendChild(document.createTextNode(s.name));
      var sub = document.createElement('div');
      sub.className = 'book-sub';
      sub.appendChild(document.createTextNode(s.count + (s.count === 1 ? ' issue' : ' issues')));
      card.appendChild(title);
      card.appendChild(sub);
      card.addEventListener('click', function () {
        state.activeSeries = s.name;
        setTab('all');
      });
      sGrid.appendChild(card);
    });
  }

  function loadAllBookmarks() {
    var list = $('bookmarks-list');
    var empty = $('bookmarks-empty');
    if (!list) { return; }
    fetch('/api/books/bookmarks', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        clear(list);
        var rows = (data && data.bookmarks) || [];
        if (empty) { empty.hidden = rows.length > 0; }
        rows.forEach(function (bm) {
          var book = findBookById(bm.book_id);
          if (!book) { return; }
          var row = document.createElement('div');
          row.className = 'bm-row';
          row.setAttribute('role', 'listitem');
          var main = document.createElement('button');
          main.type = 'button';
          main.className = 'bm-main';
          var thumb = document.createElement('div');
          thumb.className = 'bm-thumb lj-img-outline';
          var img = document.createElement('img');
          img.src = coverUrl(book.id);
          img.alt = '';
          img.loading = 'lazy';
          img.onerror = function () { clear(thumb); thumb.textContent = (book.title || '?').charAt(0).toUpperCase(); };
          thumb.appendChild(img);
          var info = document.createElement('div');
          info.className = 'bm-info';
          var t = document.createElement('div');
          t.className = 'bm-title';
          t.textContent = book.title;
          var unit = book.format === 'epub' ? 'Chapter ' : 'Page ';
          var sub = document.createElement('div');
          sub.className = 'bm-sub';
          sub.textContent = unit + bm.page_number + (bm.label ? (' \u00b7 ' + bm.label) : '');
          info.appendChild(t);
          info.appendChild(sub);
          main.appendChild(thumb);
          main.appendChild(info);
          main.addEventListener('click', function () {
            openReader(book);
            setTimeout(function () {
              if (state.book && state.book.id === book.id) {
                state.page = bm.page_number;
                renderReader();
              }
            }, 180);
          });
          var del = document.createElement('button');
          del.type = 'button';
          del.className = 'drawer-del';
          del.setAttribute('aria-label', 'Delete bookmark');
          del.textContent = '\u00d7';
          del.addEventListener('click', function () {
            fetch('/api/books/bookmarks', {
              method: 'POST',
              credentials: 'same-origin',
              headers: { 'Content-Type': 'application/json', 'Origin': window.location.origin },
              body: JSON.stringify({ action: 'delete', id: bm.id })
            }).then(function () { loadAllBookmarks(); }).catch(function () {});
          });
          row.appendChild(main);
          row.appendChild(del);
          list.appendChild(row);
        });
      })
      .catch(function () { if (empty) { empty.hidden = false; } });
  }

  function setTab(tab) {
    state.tab = tab;
    if (tab !== 'all') { state.activeSeries = ''; }
    ['all', 'series', 'bookmarks'].forEach(function (name) {
      var active = name === tab;
      var btn = $('tab-' + name);
      if (btn) {
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
      }
      if ($('panel-' + name)) { $('panel-' + name).hidden = !active; }
    });
    if ($('books-tools')) { $('books-tools').hidden = tab !== 'all'; }
    syncGliders(false);
    renderHub();
    if (tab === 'bookmarks') { loadAllBookmarks(); }
  }

  function preloadAround(book, pageNum) {
    for (var offset = 1; offset <= 2; offset++) {
      var target = pageNum + offset;
      if (target >= 1 && target <= book.page_count) {
        var img = new Image();
        img.src = pageUrl(book.id, target);
      }
    }
  }

  function persistProgress(book, page, mode, direction) {
    if (!book) { return Promise.resolve(); }
    return fetch('/api/books/progress', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'Origin': window.location.origin },
      body: JSON.stringify({
        book_id: book.id,
        page_number: page,
        reading_mode: mode,
        direction: direction
      })
    }).then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
      if (data && data.progress) {
        book.progress = data.progress;
      }
    }).catch(function () {});
  }

  function flushSaveProgress() {
    if (!saveTimer) { return; }
    clearTimeout(saveTimer);
    saveTimer = null;
    if (state.book) {
      persistProgress(state.book, state.page, state.mode, state.direction);
    }
  }

  function scheduleSaveProgress() {
    if (!state.book) { return; }
    if (saveTimer) { clearTimeout(saveTimer); }
    var book = state.book;
    var page = state.page;
    var mode = state.mode;
    var direction = state.direction;
    saveTimer = setTimeout(function () {
      saveTimer = null;
      persistProgress(book, page, mode, direction);
    }, 350);
  }

  function findBookById(bookId) {
    if (!bookId) { return null; }
    for (var i = 0; i < state.items.length; i++) {
      if (state.items[i].id === bookId) { return state.items[i]; }
    }
    return null;
  }

  function epubAssetUrl(bookId, member) {
    return '/api/books/epub/asset?id=' + encodeURIComponent(bookId) + '&member=' + encodeURIComponent(member);
  }

  function appendFormattedRuns(parent, block) {
    var runs = block && Array.isArray(block.runs) ? block.runs : null;
    if (!runs || !runs.length) {
      parent.appendChild(document.createTextNode((block && block.text) || ''));
      return;
    }
    runs.forEach(function (run) {
      var node = document.createTextNode(run.text || '');
      if (run.code) {
        var c = document.createElement('code');
        c.appendChild(node);
        node = c;
      }
      if (run.b) {
        var s = document.createElement('strong');
        s.appendChild(node);
        node = s;
      }
      if (run.i) {
        var em = document.createElement('em');
        em.appendChild(node);
        node = em;
      }
      if (run.u) {
        var u = document.createElement('u');
        u.appendChild(node);
        node = u;
      }
      if (run.sup) {
        var sup = document.createElement('sup');
        sup.appendChild(node);
        node = sup;
      }
      if (run.sub) {
        var sub = document.createElement('sub');
        sub.appendChild(node);
        node = sub;
      }
      if (run.ch && Number(run.ch) > 0) {
        var targetCh = Number(run.ch);
        var link = document.createElement('a');
        link.className = 'reader-epub-link';
        link.href = '?read=' + encodeURIComponent((state.book && state.book.id) || '') + '&page=' + encodeURIComponent(targetCh);
        link.appendChild(node);
        link.addEventListener('click', function (ev) {
          ev.preventDefault();
          if (!state.book || targetCh === state.page) { return; }
          state.pendingFlip = targetCh > state.page ? 'fwd' : 'back';
          state.page = Math.max(1, Math.min(state.book.page_count, targetCh));
          renderReader();
        });
        node = link;
      }
      parent.appendChild(node);
    });
  }

  function clearChapterHighlights() {
    var prose = document.querySelector('.reader-epub-prose');
    if (prose) {
      var marks = prose.querySelectorAll('mark.reader-hit');
      for (var i = marks.length - 1; i >= 0; i--) {
        var m = marks[i];
        if (m.parentNode) {
          m.parentNode.replaceChild(document.createTextNode(m.textContent || ''), m);
        }
      }
      prose.normalize();
    }
    state.searchHits = [];
    state.searchIdx = -1;
    if ($('reader-search-count')) { $('reader-search-count').textContent = '0 / 0'; }
  }

  function runChapterSearch(rawQuery) {
    clearChapterHighlights();
    var q = String(rawQuery || '').trim();
    var prose = document.querySelector('.reader-epub-prose');
    if (!q || !prose) { return; }
    var qLow = q.toLowerCase();
    var walker = document.createTreeWalker(prose, NodeFilter.SHOW_TEXT, null);
    var nodes = [];
    var cur;
    while ((cur = walker.nextNode())) {
      if (cur.nodeValue && cur.nodeValue.toLowerCase().indexOf(qLow) !== -1) {
        nodes.push(cur);
      }
    }
    var hits = [];
    nodes.forEach(function (textNode) {
      var txt = textNode.nodeValue || '';
      var low = txt.toLowerCase();
      var idx = 0;
      var found = low.indexOf(qLow, idx);
      if (found === -1) { return; }
      var frag = document.createDocumentFragment();
      while (found !== -1) {
        if (found > idx) {
          frag.appendChild(document.createTextNode(txt.slice(idx, found)));
        }
        var mark = document.createElement('mark');
        mark.className = 'reader-hit';
        mark.textContent = txt.slice(found, found + q.length);
        frag.appendChild(mark);
        hits.push(mark);
        idx = found + q.length;
        found = low.indexOf(qLow, idx);
      }
      if (idx < txt.length) {
        frag.appendChild(document.createTextNode(txt.slice(idx)));
      }
      if (textNode.parentNode) { textNode.parentNode.replaceChild(frag, textNode); }
    });
    state.searchHits = hits;
    if (hits.length) {
      jumpSearchHit(0);
    }
  }

  function jumpSearchHit(idx) {
    var hits = state.searchHits;
    if (!hits.length) {
      if ($('reader-search-count')) { $('reader-search-count').textContent = '0 / 0'; }
      return;
    }
    if (state.searchIdx >= 0 && hits[state.searchIdx]) {
      hits[state.searchIdx].classList.remove('is-current');
    }
    state.searchIdx = ((idx % hits.length) + hits.length) % hits.length;
    var active = hits[state.searchIdx];
    active.classList.add('is-current');
    if (active.scrollIntoView) { active.scrollIntoView({ behavior: 'smooth', block: 'center' }); }
    if (state.book && state.book.format === 'epub' && resolveEpubLayout() === 'spread' && state.spreadStep > 0) {
      var vp = document.querySelector('.reader-epub-viewport');
      var prose = document.querySelector('.reader-epub-prose');
      if (vp && prose) {
        var markRect = active.getBoundingClientRect();
        var proseRect = prose.getBoundingClientRect();
        var relLeft = markRect.left - proseRect.left;
        var targetSpread = Math.max(0, Math.min(state.totalSpreads - 1, Math.floor(relLeft / state.spreadStep)));
        if (targetSpread !== state.spreadIndex) {
          applySpreadIndex(targetSpread, targetSpread > state.spreadIndex ? 'fwd' : 'back');
        }
      }
    }
    if ($('reader-search-count')) {
      $('reader-search-count').textContent = (state.searchIdx + 1) + ' / ' + hits.length;
    }
  }

  function resolveEpubLayout() {
    if (state.epubLayout === 'single' || state.epubLayout === 'spread') {
      return state.epubLayout;
    }
    return (window.innerWidth >= 960 && window.innerWidth >= window.innerHeight) ? 'spread' : 'single';
  }

  var activeTurnLayer = null;
  var activeTurnAnims = [];
  var activeTurnRaf = 0;
  var activeTurnTimer = 0;
  var activeTurnCtrl = null;

  function clearPageTurn() {
    if (activeTurnRaf) { cancelAnimationFrame(activeTurnRaf); activeTurnRaf = 0; }
    if (activeTurnTimer) { clearTimeout(activeTurnTimer); activeTurnTimer = 0; }
    activeTurnCtrl = null;
    for (var i = 0; i < activeTurnAnims.length; i++) {
      try { activeTurnAnims[i].cancel(); } catch (_) {}
    }
    activeTurnAnims = [];
    if (activeTurnLayer && activeTurnLayer.parentNode) {
      activeTurnLayer.parentNode.removeChild(activeTurnLayer);
    }
    activeTurnLayer = null;
  }

  function cloneViewportHalf(article, side) {
    var vp = article.querySelector('.reader-epub-viewport');
    if (!vp) { return null; }
    var artRect = article.getBoundingClientRect();
    var vpRect = vp.getBoundingClientRect();
    var clone = vp.cloneNode(true);
    // Lock clone dimensions explicitly because parent is positioned, not flex.
    clone.style.flex = 'none';
    clone.style.width = vpRect.width + 'px';
    clone.style.height = vpRect.height + 'px';
    clone.style.overflow = 'hidden';
    var inner = document.createElement('div');
    inner.className = 'reader-turn-face-inner';
    inner.style.position = 'absolute';
    inner.style.overflow = 'hidden';
    inner.style.top = (vpRect.top - artRect.top) + 'px';
    inner.style.height = vpRect.height + 'px';
    inner.style.width = vpRect.width + 'px';
    inner.style.left = (side === 'right'
      ? (vpRect.left - (artRect.left + artRect.width / 2))
      : (vpRect.left - artRect.left)) + 'px';
    inner.style.fontSize = article.style.fontSize || '';
    inner.appendChild(clone);
    return inner;
  }

  // Sutherland-Hodgman half-plane clip keeping points where dot(p - m, n) <= 0.
  function clipPolyHalfPlane(poly, mx, my, nx, ny) {
    if (!poly.length) { return []; }
    var out = [];
    var n = poly.length;
    for (var i = 0; i < n; i++) {
      var a = poly[i];
      var b = poly[(i + 1) % n];
      var da = (a[0] - mx) * nx + (a[1] - my) * ny;
      var db = (b[0] - mx) * nx + (b[1] - my) * ny;
      var aIn = da <= 0;
      var bIn = db <= 0;
      if (aIn && bIn) {
        out.push(b);
      } else if (aIn && !bIn) {
        var t1 = da / (da - db);
        out.push([a[0] + t1 * (b[0] - a[0]), a[1] + t1 * (b[1] - a[1])]);
      } else if (!aIn && bIn) {
        var t2 = da / (da - db);
        out.push([a[0] + t2 * (b[0] - a[0]), a[1] + t2 * (b[1] - a[1])]);
        out.push(b);
      }
    }
    return out;
  }

  function reflectPtAcrossLine(pt, mx, my, ux, uy) {
    var d = (pt[0] - mx) * ux + (pt[1] - my) * uy;
    return [pt[0] - 2 * d * ux, pt[1] - 2 * d * uy];
  }

  function polyCss(poly, ox, oy) {
    if (!poly.length) { return 'polygon(0 0, 0 0, 0 0)'; }
    var parts = [];
    for (var i = 0; i < poly.length; i++) {
      parts.push((poly[i][0] - ox).toFixed(1) + 'px ' + (poly[i][1] - oy).toFixed(1) + 'px');
    }
    return 'polygon(' + parts.join(', ') + ')';
  }

  function captureTurnState(article, flipDir) {
    var reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (!article || !flipDir || reduced || typeof article.animate !== 'function') { return null; }
    clearPageTurn();
    var isSpread = resolveEpubLayout() === 'spread';
    var artRect = article.getBoundingClientRect();
    if (isSpread && artRect.width > 120 && article.querySelector('.reader-epub-viewport')) {
      return {
        kind: 'curl',
        flipDir: flipDir,
        oldLeft: cloneViewportHalf(article, 'left'),
        oldRight: cloneViewportHalf(article, 'right')
      };
    }
    var slide = document.createElement('div');
    slide.className = 'reader-turn-slide';
    var cArt = article.cloneNode(true);
    cArt.style.height = '100%';
    cArt.style.margin = '0';
    cArt.style.border = '0';
    cArt.style.boxShadow = 'none';
    slide.appendChild(cArt);
    return { kind: 'slide', flipDir: flipDir, slide: slide };
  }

  function applyCurlFrame(ctrl, rawProgress) {
    var p = Math.max(0, Math.min(1, rawProgress));
    // Ease-in-out cubic so the sheet lifts softly, sweeps briskly, and touches down at zero velocity.
    var e = p < 0.5 ? 4 * p * p * p : 1 - Math.pow(-2 * p + 2, 3) / 2;
    var W = ctrl.W;
    var H = ctrl.H;
    var P = W / 2;
    var fwd = ctrl.fwd;

    // Work in canonical forward coordinates (lifting bottom-right (W, H) -> (0, H)),
    // then mirror horizontally for backward flips.
    var cx = W;
    var cy = H;
    var lift = Math.min(H * 0.28, P * 0.42);
    var fx = W * (1 - e);
    var fy = H - Math.sin(e * Math.PI) * lift;
    if (p <= 0.002) { fx = W - 2; fy = H - 1; }
    if (p >= 0.996) { fx = 0; fy = H; }

    var vx = cx - fx;
    var vy = cy - fy;
    var vlen = Math.hypot(vx, vy) || 1;
    var ux = vx / vlen;
    var uy = vy / vlen;
    var mx = (cx + fx) / 2;
    var my = (cy + fy) / 2;

    var rightRect = [[P, 0], [W, 0], [W, H], [P, H]];
    var unpeeled = clipPolyHalfPlane(rightRect, mx, my, ux, uy);
    var peeled = clipPolyHalfPlane(rightRect, mx, my, -ux, -uy);
    var reflected = [];
    for (var i = 0; i < peeled.length; i++) {
      reflected.push(reflectPtAcrossLine(peeled[i], mx, my, ux, uy));
    }

    // Bottom edge fold intersection B determines the exact rigid angle of the back page.
    var bx = Math.abs(ux) > 0.001 ? mx - ((H - my) * uy) / ux : mx;
    var by = H;
    var angleRad = Math.atan2(by - fy, bx - fx);
    var angleDeg = (angleRad * 180) / Math.PI;
    var lineAngleDeg = (Math.atan2(uy, ux) * 180) / Math.PI;
    // Only fade shadows/crease as the paper settles flat — keep the landed incoming page at opacity 1
    // so the outgoing opposite page never flashes back through before cleanup.
    var shadowFade = p > 0.76 ? Math.max(0, 1 - (p - 0.76) / 0.24) : 1;

    var mapX = function (x) { return fwd ? x : (W - x); };
    var mapPoly = function (poly) {
      if (fwd) { return poly; }
      var out = [];
      for (var j = 0; j < poly.length; j++) { out.push([W - poly[j][0], poly[j][1]]); }
      return out;
    };

    var mUnpeeled = mapPoly(unpeeled);
    var mPeeled = mapPoly(peeled);
    var mReflected = mapPoly(reflected);

    if (mUnpeeled.length < 3 || p >= 0.996) {
      ctrl.oldPage.style.visibility = 'hidden';
    } else {
      ctrl.oldPage.style.visibility = 'visible';
      ctrl.oldPage.style.clipPath = polyCss(mUnpeeled, fwd ? P : 0, 0);
    }
    ctrl.shadowUnder.style.clipPath = polyCss(mPeeled, 0, 0);
    ctrl.shadowUnder.style.opacity = String(shadowFade);
    ctrl.backClip.style.clipPath = polyCss(mReflected, 0, 0);
    ctrl.crease.style.opacity = String(shadowFade);
    if (shadowFade > 0.02) {
      var dsX = fwd ? -8 : 8;
      var dsAlpha = ((ctrl.isDaylight ? 0.26 : 0.42) * shadowFade).toFixed(3);
      ctrl.backWrap.style.filter = 'drop-shadow(' + dsX + 'px 6px 18px rgba(' + (ctrl.isDaylight ? '31, 27, 22' : '0, 0, 0') + ', ' + dsAlpha + '))';
    } else {
      ctrl.backWrap.style.filter = 'none';
    }

    var mMx = mapX(mx);
    var mLineAngle = fwd ? lineAngleDeg : -lineAngleDeg;
    // Bar height is 3*H with top: -H, so its 50% vertical midline sits at +0.5*H.
    var barY = my - 0.5 * H;
    ctrl.shadowBar.style.transform = 'translate3d(' + (fwd ? mMx : (mMx - 120)).toFixed(1) + 'px, ' + barY.toFixed(1) + 'px, 0) rotate(' + mLineAngle.toFixed(2) + 'deg)';
    ctrl.shadowBar.style.transformOrigin = fwd ? '0% 50%' : '100% 50%';
    ctrl.shadowBar.style.marginLeft = '0';

    // Back face shows the incoming opposite page upright & un-mirrored, anchored at F and tilted along the fold.
    var mFx = mapX(fx);
    if (fwd) {
      ctrl.backPage.style.left = mFx.toFixed(1) + 'px';
      ctrl.backPage.style.top = (fy - H).toFixed(1) + 'px';
      ctrl.backPage.style.transformOrigin = '0% 100%';
      ctrl.backPage.style.transform = 'rotate(' + angleDeg.toFixed(2) + 'deg)';
      ctrl.crease.style.transformOrigin = '100% 50%';
      ctrl.crease.style.transform = 'translate3d(' + (mMx - 140).toFixed(1) + 'px, ' + barY.toFixed(1) + 'px, 0) rotate(' + mLineAngle.toFixed(2) + 'deg)';
    } else {
      ctrl.backPage.style.left = (mFx - P).toFixed(1) + 'px';
      ctrl.backPage.style.top = (fy - H).toFixed(1) + 'px';
      ctrl.backPage.style.transformOrigin = '100% 100%';
      ctrl.backPage.style.transform = 'rotate(' + (-angleDeg).toFixed(2) + 'deg)';
      ctrl.crease.style.transformOrigin = '0% 50%';
      ctrl.crease.style.transform = 'translate3d(' + mMx.toFixed(1) + 'px, ' + barY.toFixed(1) + 'px, 0) rotate(' + mLineAngle.toFixed(2) + 'deg)';
    }
    // Hide the stationary outgoing opposite cover once the incoming page completely settles over it.
    if (p >= 0.996 && ctrl.cover) {
      ctrl.cover.style.visibility = 'hidden';
    }
  }

  function playTurnAnimation(article, snap) {
    if (!article || !snap) { return; }
    clearPageTurn();
    var layer = document.createElement('div');
    layer.className = 'reader-turn-layer';
    layer.setAttribute('aria-hidden', 'true');

    if (snap.kind === 'curl') {
      var fwd = snap.flipDir === 'fwd';
      var artRect = article.getBoundingClientRect();
      var W = artRect.width;
      var H = artRect.height;
      var P = W / 2;

      var cover = document.createElement('div');
      cover.className = 'reader-turn-cover ' + (fwd ? 'is-left' : 'is-right');
      var coverInner = fwd ? snap.oldLeft : snap.oldRight;
      if (coverInner) { cover.appendChild(coverInner); }
      layer.appendChild(cover);

      var oldPage = document.createElement('div');
      oldPage.className = 'reader-curl-old ' + (fwd ? 'is-right' : 'is-left');
      var oldInner = fwd ? snap.oldRight : snap.oldLeft;
      if (oldInner) { oldPage.appendChild(oldInner); }
      layer.appendChild(oldPage);

      var shadowUnder = document.createElement('div');
      shadowUnder.className = 'reader-curl-shadow-under';
      var shadowBar = document.createElement('div');
      shadowBar.className = 'reader-curl-shadow-bar' + (fwd ? '' : ' is-back');
      shadowUnder.appendChild(shadowBar);
      layer.appendChild(shadowUnder);

      var backWrap = document.createElement('div');
      backWrap.className = 'reader-curl-back-wrap' + (fwd ? '' : ' is-back');
      var backClip = document.createElement('div');
      backClip.className = 'reader-curl-back';
      var backPage = document.createElement('div');
      backPage.className = 'reader-curl-back-page';
      backPage.style.width = P + 'px';
      backPage.style.height = H + 'px';
      var backInner = cloneViewportHalf(article, fwd ? 'left' : 'right');
      if (backInner) { backPage.appendChild(backInner); }
      var crease = document.createElement('div');
      crease.className = 'reader-curl-crease' + (fwd ? '' : ' is-back');
      backClip.appendChild(backPage);
      backClip.appendChild(crease);
      backWrap.appendChild(backClip);
      layer.appendChild(backWrap);

      article.appendChild(layer);
      activeTurnLayer = layer;

      var dur = 560;
      var ctrl = {
        W: W, H: H, fwd: fwd, isDaylight: state.readerSurface === 'daylight',
        cover: cover, oldPage: oldPage, shadowUnder: shadowUnder, shadowBar: shadowBar,
        backWrap: backWrap, backClip: backClip, backPage: backPage, crease: crease,
        setProgress: function (p) { applyCurlFrame(ctrl, p); },
        finish: function () { if (activeTurnLayer === layer) { clearPageTurn(); } }
      };
      activeTurnCtrl = ctrl;
      applyCurlFrame(ctrl, 0.02);

      var startTs = performance.now();
      var tick = function (now) {
        if (activeTurnLayer !== layer) { return; }
        var p = Math.min(1, (now - startTs) / dur);
        applyCurlFrame(ctrl, p);
        if (p < 1) {
          activeTurnRaf = requestAnimationFrame(tick);
        } else {
          clearPageTurn();
        }
      };
      activeTurnRaf = requestAnimationFrame(tick);
      activeTurnTimer = setTimeout(function () {
        if (activeTurnLayer === layer) { clearPageTurn(); }
      }, dur + 200);
      return;
    }

    var durSlide = 300;
    layer.appendChild(snap.slide);
    article.appendChild(layer);
    activeTurnLayer = layer;
    var endX = snap.flipDir === 'fwd' ? '-100%' : '100%';
    var anim = snap.slide.animate([
      { transform: 'translate3d(0,0,0)', opacity: 1 },
      { transform: 'translate3d(' + endX + ',0,0)', opacity: 0.92 }
    ], { duration: durSlide, easing: 'cubic-bezier(0.36, 0.04, 0.22, 1)', fill: 'both' });
    activeTurnAnims = [anim];
    var done = function () { if (activeTurnLayer === layer) { clearPageTurn(); } };
    anim.onfinish = done;
    activeTurnTimer = setTimeout(done, durSlide + 80);
  }

  function updateSpreadFooter() {
    if (!state.book || state.book.format !== 'epub') { return; }
    var ch = state.page;
    var chTotal = state.book.page_count;
    var isSpread = resolveEpubLayout() === 'spread';
    var fRight = document.querySelector('.reader-epub-foot-right');
    if (isSpread && state.totalSpreads > 1) {
      var leftPage = state.spreadIndex * 2 + 1;
      var rightPage = Math.min(state.totalCols, leftPage + 1);
      var pageRange = rightPage > leftPage ? (leftPage + '\u2013' + rightPage) : String(leftPage);
      if (fRight) { fRight.textContent = 'Page ' + pageRange + ' of ' + state.totalCols + ' \u00b7 Ch. ' + ch + '/' + chTotal; }
      if ($('reader-bottom-label')) { $('reader-bottom-label').textContent = 'Ch. ' + ch + '/' + chTotal + ' \u00b7 ' + (state.spreadIndex + 1) + '/' + state.totalSpreads; }
    } else {
      if (fRight) { fRight.textContent = 'Chapter ' + ch + ' of ' + chTotal; }
      if ($('reader-bottom-label')) { $('reader-bottom-label').textContent = 'Ch. ' + ch + ' of ' + chTotal; }
    }
  }

  function paginateEpubSpread(keepPosition) {
    var vp = document.querySelector('.reader-epub-viewport');
    var prose = document.querySelector('.reader-epub-prose');
    if (!vp || !prose) { return; }
    var isSpread = resolveEpubLayout() === 'spread';
    if (!isSpread) {
      prose.style.columnCount = '';
      prose.style.columnWidth = '';
      prose.style.columnGap = '';
      prose.style.transform = '';
      state.spreadIndex = 0;
      state.totalSpreads = 1;
      state.totalCols = 1;
      state.spreadStep = 0;
      updateSpreadFooter();
      return;
    }
    var gap = 56;
    var vpW = vp.getBoundingClientRect().width;
    if (vpW < 240) { return; }
    var colW = (vpW - gap) / 2;
    var colStep = colW + gap;
    prose.style.columnCount = '2';
    prose.style.columnWidth = '';
    prose.style.columnGap = gap + 'px';
    prose.style.transform = 'translate3d(0,0,0)';
    var totalCols = Math.max(1, Math.round((prose.scrollWidth + gap) / colStep));
    var totalSpreads = Math.max(1, Math.ceil(totalCols / 2));
    state.totalCols = totalCols;
    state.totalSpreads = totalSpreads;
    state.spreadStep = vpW + gap;
    if (!keepPosition) {
      if (state.pendingSpread === 'last') {
        state.spreadIndex = totalSpreads - 1;
      } else {
        state.spreadIndex = 0;
      }
      state.pendingSpread = 'first';
    } else {
      state.spreadIndex = Math.max(0, Math.min(totalSpreads - 1, state.spreadIndex));
    }
    prose.style.transform = 'translate3d(' + (-(state.spreadIndex * state.spreadStep)).toFixed(2) + 'px, 0, 0)';
    updateSpreadFooter();
  }

  function applySpreadIndex(nextIdx, flipDir) {
    var prose = document.querySelector('.reader-epub-prose');
    var article = document.querySelector('.reader-epub-body');
    if (!prose || !article) { return; }
    var snap = flipDir ? captureTurnState(article, flipDir) : null;
    state.spreadIndex = Math.max(0, Math.min(state.totalSpreads - 1, nextIdx));
    prose.style.transform = 'translate3d(' + (-(state.spreadIndex * state.spreadStep)).toFixed(2) + 'px, 0, 0)';
    updateSpreadFooter();
    if (snap) { playTurnAnimation(article, snap); }
  }

  function applyReaderAppearance() {
    var reader = $('reader');
    if (reader) {
      reader.dataset.readerSurface = state.readerSurface;
      reader.dataset.epubLayout = resolveEpubLayout();
    }
    if ($('reader-fs-label')) { $('reader-fs-label').textContent = state.fontSize + 'px'; }
    var body = document.querySelector('.reader-epub-body');
    if (body) { body.style.fontSize = state.fontSize + 'px'; }
    document.querySelectorAll('[data-rsurface]').forEach(function (btn) {
      var on = btn.getAttribute('data-rsurface') === state.readerSurface;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-checked', on ? 'true' : 'false');
    });
    document.querySelectorAll('[data-rlayout]').forEach(function (btn) {
      var on = btn.getAttribute('data-rlayout') === state.epubLayout;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-checked', on ? 'true' : 'false');
    });
    if (state.book && state.book.format === 'epub') {
      paginateEpubSpread(true);
    }
  }

  function toggleAppearancePopover(forceOpen) {
    var pop = $('reader-appearance-pop');
    var btn = $('reader-appearance-btn');
    if (!pop) { return; }
    var open = typeof forceOpen === 'boolean' ? forceOpen : pop.hidden;
    pop.hidden = !open;
    if (btn) { btn.setAttribute('aria-expanded', open ? 'true' : 'false'); }
    if (open) {
      toggleDrawer(false);
      toggleSearchBar(false);
    }
  }

  function toggleSearchBar(forceOpen) {
    var bar = $('reader-search-bar');
    var btn = $('reader-search-btn');
    if (!bar) { return; }
    var open = typeof forceOpen === 'boolean' ? forceOpen : bar.hidden;
    bar.hidden = !open;
    if (btn) { btn.setAttribute('aria-expanded', open ? 'true' : 'false'); }
    if (open) {
      toggleDrawer(false);
      toggleAppearancePopover(false);
      setTimeout(function () { if ($('reader-search-input')) { $('reader-search-input').focus(); } }, 20);
    } else {
      clearChapterHighlights();
    }
  }

  function renderEpubChapter(book, chapterNum, container, turnSnap) {
    var seq = ++state.epubLoadSeq;
    var existing = container.querySelector('.reader-epub-body');
    var article;
    if (!existing) {
      clear(container);
      article = document.createElement('article');
      article.className = 'reader-epub-body lj-specular-top';
      article.dataset.bookId = book.id;
      article.style.fontSize = state.fontSize + 'px';
      var loading = document.createElement('p');
      loading.className = 'books-muted';
      loading.appendChild(document.createTextNode('Loading chapter\u2026'));
      article.appendChild(loading);
      container.appendChild(article);
    }

    fetch('/api/books/epub/chapter?id=' + encodeURIComponent(book.id) + '&chapter=' + encodeURIComponent(chapterNum), {
      credentials: 'same-origin'
    }).then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
      if (seq !== state.epubLoadSeq) { return; }
      if (!state.book || state.book.id !== book.id || state.page !== chapterNum) { return; }
      var nextArticle = document.createElement('article');
      nextArticle.className = 'reader-epub-body lj-specular-top';
      nextArticle.dataset.bookId = book.id;
      nextArticle.style.fontSize = state.fontSize + 'px';

      if (!data || !data.blocks || !data.blocks.length) {
        var empty = document.createElement('p');
        empty.className = 'books-muted';
        empty.appendChild(document.createTextNode('Empty chapter.'));
        nextArticle.appendChild(empty);
        clear(container);
        container.appendChild(nextArticle);
        return;
      }

      var tocEntry = state.toc.find(function (t) { return t.chapter === chapterNum; });
      var chTitle = (tocEntry && tocEntry.title) || data.title || ('Chapter ' + chapterNum);
      var subBits = [];
      if (book.author) { subBits.push(book.author); }
      subBits.push(chTitle);
      if ($('reader-page-label')) { $('reader-page-label').textContent = subBits.join(' \u00b7 '); }

      var prose = document.createElement('div');
      prose.className = 'reader-epub-prose';

      var firstIsHeading = data.blocks[0] && data.blocks[0].type === 'h';
      var head = document.createElement('header');
      head.className = 'reader-epub-head';
      var kicker = document.createElement('span');
      kicker.className = 'reader-epub-kicker lj-mono';
      kicker.textContent = 'Chapter ' + chapterNum + ' of ' + book.page_count;
      var h2 = document.createElement('h2');
      if (firstIsHeading) {
        appendFormattedRuns(h2, data.blocks[0]);
      } else {
        h2.textContent = chTitle;
      }
      head.appendChild(kicker);
      head.appendChild(h2);
      prose.appendChild(head);

      var listEl = null;
      data.blocks.forEach(function (block, idx) {
        if (idx === 0 && firstIsHeading) { return; }
        if (block.type === 'li') {
          if (!listEl) {
            listEl = document.createElement('ul');
            prose.appendChild(listEl);
          }
          var li = document.createElement('li');
          appendFormattedRuns(li, block);
          listEl.appendChild(li);
          return;
        }
        listEl = null;
        if (block.type === 'hr') {
          prose.appendChild(document.createElement('hr'));
        } else if (block.type === 'h') {
          var lvl = Math.min(4, Math.max(3, Number(block.level || 3)));
          var hEl = document.createElement('h' + lvl);
          appendFormattedRuns(hEl, block);
          prose.appendChild(hEl);
        } else if (block.type === 'quote') {
          var q = document.createElement('blockquote');
          appendFormattedRuns(q, block);
          prose.appendChild(q);
        } else if (block.type === 'img' && block.member) {
          var fig = document.createElement('figure');
          fig.className = 'reader-epub-figure';
          var img = document.createElement('img');
          img.src = epubAssetUrl(book.id, block.member);
          img.alt = block.alt || '';
          img.loading = 'lazy';
          fig.appendChild(img);
          if (block.alt) {
            var cap = document.createElement('figcaption');
            cap.textContent = block.alt;
            fig.appendChild(cap);
          }
          prose.appendChild(fig);
        } else {
          var p = document.createElement('p');
          appendFormattedRuns(p, block);
          prose.appendChild(p);
        }
      });

      var foot = document.createElement('div');
      foot.className = 'reader-epub-foot lj-mono';
      var fLeft = document.createElement('span');
      fLeft.textContent = book.title;
      var fRight = document.createElement('span');
      fRight.className = 'reader-epub-foot-right';
      fRight.textContent = 'Chapter ' + chapterNum + ' of ' + book.page_count;
      foot.appendChild(fLeft);
      foot.appendChild(fRight);

      var vp = document.createElement('div');
      vp.className = 'reader-epub-viewport';
      vp.appendChild(prose);
      nextArticle.appendChild(vp);
      nextArticle.appendChild(foot);

      // Swap DOM, paginate, and mount the pre-captured outgoing leaf in the same tick
      // so the new chapter heading never flashes before the page turn starts.
      clear(container);
      container.appendChild(nextArticle);
      $('reader-stage').scrollTop = 0;

      paginateEpubSpread(false);
      prose.querySelectorAll('img').forEach(function (im) {
        if (!im.complete) {
          im.addEventListener('load', function () { paginateEpubSpread(true); });
        }
      });

      if (turnSnap) { playTurnAnimation(nextArticle, turnSnap); }

      if ($('reader-search-bar') && !$('reader-search-bar').hidden && $('reader-search-input') && $('reader-search-input').value.trim()) {
        runChapterSearch($('reader-search-input').value);
      }
    }).catch(function () {
      if (seq !== state.epubLoadSeq) { return; }
      var errArticle = document.createElement('article');
      errArticle.className = 'reader-epub-body lj-specular-top';
      errArticle.dataset.bookId = book.id;
      errArticle.style.fontSize = state.fontSize + 'px';
      var err = document.createElement('p');
      err.className = 'books-muted';
      err.appendChild(document.createTextNode('Could not load chapter.'));
      errArticle.appendChild(err);
      clear(container);
      container.appendChild(errArticle);
    });
  }

  function findBookmarkForPage(pageNum) {
    for (var i = 0; i < state.bookmarks.length; i++) {
      if (state.bookmarks[i].page_number === pageNum) { return state.bookmarks[i]; }
    }
    return null;
  }

  function syncBookmarkButton() {
    var btn = $('reader-bookmark-btn');
    if (!btn) { return; }
    btn.hidden = !state.book;
    var active = !!findBookmarkForPage(state.page);
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    btn.setAttribute('title', active ? 'Remove bookmark' : 'Bookmark');
  }

  function renderDrawer() {
    var bmList = $('reader-drawer-bookmarks');
    var tocList = $('reader-drawer-toc');
    if (!bmList || !tocList) { return; }
    clear(bmList);
    if (!state.bookmarks.length) {
      var empty = document.createElement('p');
      empty.className = 'books-muted';
      empty.style.padding = '8px 6px';
      empty.appendChild(document.createTextNode('No bookmarks yet. Tap \u2606 in the top bar to save your spot.'));
      bmList.appendChild(empty);
    } else {
      var unit = (state.book && state.book.format === 'epub') ? 'Chapter ' : 'Page ';
      state.bookmarks.forEach(function (bm) {
        var row = document.createElement('div');
        row.className = 'drawer-item' + (bm.page_number === state.page ? ' active' : '');
        var main = document.createElement('button');
        main.type = 'button';
        main.className = 'drawer-item-main';
        main.style.cssText = 'border:0;background:transparent;color:inherit;font:inherit;text-align:left;cursor:pointer;padding:0;';
        main.appendChild(document.createTextNode(bm.label || (unit + bm.page_number)));
        main.addEventListener('click', function () {
          state.page = bm.page_number;
          renderReader();
          toggleDrawer(false);
        });
        var del = document.createElement('button');
        del.type = 'button';
        del.className = 'drawer-del';
        del.setAttribute('aria-label', 'Remove bookmark');
        del.appendChild(document.createTextNode('\u00d7'));
        del.addEventListener('click', function () { deleteBookmark(bm.id); });
        row.appendChild(main);
        row.appendChild(del);
        bmList.appendChild(row);
      });
    }

    clear(tocList);
    if ($('reader-drawer-meta')) {
      if (state.toc.length) {
        $('reader-drawer-meta').hidden = false;
        $('reader-drawer-meta').textContent = state.toc.length + (state.toc.length === 1 ? ' chapter' : ' chapters');
      } else {
        $('reader-drawer-meta').hidden = true;
      }
    }
    if (!state.toc.length) {
      var noToc = document.createElement('p');
      noToc.className = 'books-muted';
      noToc.style.padding = '8px 6px';
      noToc.appendChild(document.createTextNode('No table of contents available for this format.'));
      tocList.appendChild(noToc);
    } else {
      state.toc.forEach(function (entry) {
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'drawer-item' + (entry.chapter === state.page ? ' active' : '');
        var nameSpan = document.createElement('span');
        nameSpan.className = 'drawer-item-main';
        nameSpan.textContent = entry.title || ('Chapter ' + entry.chapter);
        var numSpan = document.createElement('span');
        numSpan.className = 'drawer-item-num';
        numSpan.textContent = 'Ch. ' + entry.chapter;
        btn.appendChild(nameSpan);
        btn.appendChild(numSpan);
        btn.addEventListener('click', function () {
          if (entry.chapter !== state.page) {
            state.pendingFlip = entry.chapter > state.page ? 'fwd' : 'back';
          }
          state.page = entry.chapter;
          renderReader();
          toggleDrawer(false);
        });
        tocList.appendChild(btn);
      });
    }
  }

  function setDrawerTab(tab) {
    state.drawerTab = tab === 'toc' ? 'toc' : 'bookmarks';
    var isBm = state.drawerTab === 'bookmarks';
    if ($('drawer-tab-bookmarks')) {
      $('drawer-tab-bookmarks').classList.toggle('active', isBm);
      $('drawer-tab-bookmarks').setAttribute('aria-selected', isBm ? 'true' : 'false');
    }
    if ($('drawer-tab-toc')) {
      $('drawer-tab-toc').classList.toggle('active', !isBm);
      $('drawer-tab-toc').setAttribute('aria-selected', !isBm ? 'true' : 'false');
    }
    if ($('reader-drawer-bookmarks')) { $('reader-drawer-bookmarks').hidden = !isBm; }
    if ($('reader-drawer-toc')) { $('reader-drawer-toc').hidden = isBm; }
  }

  function toggleDrawer(forceOpen) {
    var drawer = $('reader-drawer');
    var btn = $('reader-drawer-btn');
    if (!drawer) { return; }
    var open = typeof forceOpen === 'boolean' ? forceOpen : drawer.hidden;
    drawer.hidden = !open;
    if (btn) { btn.setAttribute('aria-expanded', open ? 'true' : 'false'); }
    if (open) {
      if ($('reader-appearance-pop')) { $('reader-appearance-pop').hidden = true; }
      if ($('reader-appearance-btn')) { $('reader-appearance-btn').setAttribute('aria-expanded', 'false'); }
      if ($('reader-search-bar')) { $('reader-search-bar').hidden = true; }
      if ($('reader-search-btn')) { $('reader-search-btn').setAttribute('aria-expanded', 'false'); }
      renderDrawer();
    }
  }

  function fetchBookDetails(book) {
    state.bookmarks = [];
    state.toc = [];
    syncBookmarkButton();
    if (!book) { return; }
    fetch('/api/books/info?id=' + encodeURIComponent(book.id), { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data || !state.book || state.book.id !== book.id) { return; }
        state.bookmarks = data.bookmarks || [];
        state.toc = data.toc || [];
        if ($('drawer-tab-toc')) { $('drawer-tab-toc').hidden = !state.toc.length; }
        syncBookmarkButton();
        if ($('reader-drawer') && !$('reader-drawer').hidden) { renderDrawer(); }
      })
      .catch(function () {});
  }

  function toggleBookmark() {
    if (!state.book) { return; }
    var existing = findBookmarkForPage(state.page);
    if (existing) { deleteBookmark(existing.id); return; }
    var unit = state.book.format === 'epub' ? 'Chapter ' : 'Page ';
    var tocEntry = state.toc.find(function (t) { return t.chapter === state.page; });
    var label = (tocEntry && tocEntry.title) || (unit + state.page);
    fetch('/api/books/bookmarks', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'Origin': window.location.origin },
      body: JSON.stringify({ action: 'add', book_id: state.book.id, page_number: state.page, label: label })
    }).then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
      if (data && data.bookmarks) {
        state.bookmarks = data.bookmarks;
        syncBookmarkButton();
        renderDrawer();
      }
    }).catch(function () {});
  }

  function deleteBookmark(bmId) {
    fetch('/api/books/bookmarks', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'Origin': window.location.origin },
      body: JSON.stringify({ action: 'delete', id: bmId })
    }).then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
      if (data && data.ok) {
        state.bookmarks = state.bookmarks.filter(function (b) { return b.id !== bmId; });
        syncBookmarkButton();
        renderDrawer();
      }
    }).catch(function () {});
  }

  function renderReader() {
    var book = state.book;
    if (!book) { return; }
    var isEpub = book.format === 'epub';
    var reader = $('reader');
    reader.classList.toggle('is-epub', isEpub);
    reader.classList.toggle('is-pdf', false);
    reader.classList.toggle('mode-double', !isEpub && state.mode === 'double');
    reader.classList.toggle('mode-webtoon', !isEpub && state.mode === 'webtoon');
    reader.classList.toggle('fit-width', !isEpub && state.fit === 'width');
    reader.classList.toggle('fit-orig', !isEpub && state.fit === 'orig');
    $('reader-title').textContent = book.title;
    syncReaderUrl(book.id, state.page, 'replace');
    if ($('reader-fmt-badge')) {
      $('reader-fmt-badge').textContent = (book.format || '').toUpperCase();
    }
    var tocNow = isEpub ? state.toc.find(function (t) { return t.chapter === state.page; }) : null;
    if (isEpub) {
      var epSub = [];
      if (book.author) { epSub.push(book.author); }
      epSub.push((tocNow && tocNow.title) || ('Chapter ' + state.page));
      $('reader-page-label').textContent = epSub.join(' \u00b7 ');
    } else {
      $('reader-page-label').textContent = 'Page ' + state.page + ' / ' + book.page_count;
    }
    if ($('reader-bottom-label')) {
      $('reader-bottom-label').textContent = (isEpub ? 'Ch. ' : 'Page ') + state.page + ' of ' + book.page_count;
    }
    if ($('reader-pct')) {
      var pct = Math.min(100, Math.max(0, Math.round((state.page / Math.max(1, book.page_count)) * 100)));
      $('reader-pct').textContent = pct + '%';
    }
    $('reader-mode').hidden = isEpub;
    $('reader-dir').hidden = isEpub;
    if ($('reader-fit')) {
      $('reader-fit').hidden = isEpub || state.mode === 'webtoon';
      $('reader-fit').value = state.fit;
    }
    if ($('reader-cover-offset')) {
      $('reader-cover-offset').hidden = isEpub || state.mode !== 'double';
      $('reader-cover-offset').setAttribute('aria-pressed', state.coverOffset ? 'true' : 'false');
    }
    if ($('reader-appearance-btn')) { $('reader-appearance-btn').hidden = !isEpub; }
    if ($('reader-search-btn')) { $('reader-search-btn').hidden = !isEpub; }
    if ($('reader-drawer-btn')) { $('reader-drawer-btn').hidden = false; }
    applyReaderAppearance();
    syncBookmarkButton();
    $('reader-mode').value = state.mode;
    $('reader-dir').textContent = state.direction.toUpperCase();
    var slider = $('reader-slider');
    slider.max = String(book.page_count);
    slider.value = String(state.page);
    if ($('reader-prev-book')) { $('reader-prev-book').hidden = !book.prev_id; }
    if ($('reader-next-book')) {
      $('reader-next-book').hidden = !(book.next_id && state.page >= book.page_count);
    }

    var container = $('reader-pages');
    if (book.format === 'pdf') {
      ensurePdfReaderModule().then(function (mod) {
        if (!state.book || state.book.id !== book.id) { return; }
        mod.render({
          book: book,
          container: container,
          page: state.page,
          mode: state.mode,
          fit: state.fit,
          direction: state.direction,
          coverOffset: state.coverOffset,
          onMeta: function (numPages) {
            if (!state.book || state.book.id !== book.id) { return; }
            if (numPages > 0 && book.page_count !== numPages) {
              book.page_count = numPages;
              if (state.page > numPages) { state.page = numPages; }
            }
            $('reader-page-label').textContent = 'Page ' + state.page + ' / ' + book.page_count;
            if ($('reader-bottom-label')) { $('reader-bottom-label').textContent = 'Page ' + state.page + ' of ' + book.page_count; }
            if ($('reader-pct')) { $('reader-pct').textContent = Math.min(100, Math.max(0, Math.round((state.page / Math.max(1, book.page_count)) * 100))) + '%'; }
            if ($('reader-slider')) {
              $('reader-slider').max = String(book.page_count);
              $('reader-slider').value = String(state.page);
            }
          },
          onOutline: function (toc) {
            if (!state.book || state.book.id !== book.id || !toc || !toc.length) { return; }
            state.toc = toc;
            if ($('drawer-tab-toc')) { $('drawer-tab-toc').hidden = false; }
            if ($('reader-drawer') && !$('reader-drawer').hidden) { renderDrawer(); }
          }
        });
      }).catch(function () {
        clear(container);
        var box = document.createElement('div');
        box.className = 'reader-pdf-notice';
        var h = document.createElement('h3');
        h.textContent = 'Could not load PDF reader';
        var p = document.createElement('p');
        p.textContent = 'Please reload the page and try opening the PDF again.';
        box.appendChild(h);
        box.appendChild(p);
        container.appendChild(box);
      });
      scheduleSaveProgress();
      return;
    }
    if (isEpub) {
      var flipDir = state.pendingFlip;
      state.pendingFlip = '';
      var prevArticle = container.querySelector('.reader-epub-body');
      var sameBook = prevArticle && prevArticle.dataset.bookId === book.id;
      var turnSnap = (flipDir && sameBook) ? captureTurnState(prevArticle, flipDir) : null;
      if (!sameBook) { clear(container); }
      renderEpubChapter(book, state.page, container, turnSnap);
      scheduleSaveProgress();
      return;
    }
    clear(container);
    if (state.mode === 'webtoon') {
      for (var p = 1; p <= book.page_count; p++) {
        var wi = document.createElement('img');
        wi.src = pageUrl(book.id, p);
        wi.alt = 'Page ' + p;
        wi.loading = p <= 3 ? 'eager' : 'lazy';
        container.appendChild(wi);
      }
    } else if (state.mode === 'double' && state.page < book.page_count && !(state.coverOffset && state.page === 1)) {
      var p1 = document.createElement('img');
      p1.src = pageUrl(book.id, state.page);
      p1.alt = 'Page ' + state.page;
      var p2 = document.createElement('img');
      p2.src = pageUrl(book.id, state.page + 1);
      p2.alt = 'Page ' + (state.page + 1);
      if (state.direction === 'rtl') {
        container.appendChild(p2);
        container.appendChild(p1);
      } else {
        container.appendChild(p1);
        container.appendChild(p2);
      }
      preloadAround(book, state.page + 1);
    } else {
      var img = document.createElement('img');
      img.src = pageUrl(book.id, state.page);
      img.alt = 'Page ' + state.page;
      container.appendChild(img);
      preloadAround(book, state.page);
    }
    scheduleSaveProgress();
  }

  function stepPage(delta) {
    if (!state.book) { return; }
    if (state.book.format === 'epub' && resolveEpubLayout() === 'spread') {
      if (delta > 0 && state.spreadIndex + 1 < state.totalSpreads) {
        applySpreadIndex(state.spreadIndex + 1, 'fwd');
        return;
      }
      if (delta < 0 && state.spreadIndex > 0) {
        applySpreadIndex(state.spreadIndex - 1, 'back');
        return;
      }
      if (delta < 0 && state.page > 1) {
        state.pendingSpread = 'last';
      } else {
        state.pendingSpread = 'first';
      }
    }
    var isDouble = state.book.format !== 'epub' && state.mode === 'double';
    var mult = (isDouble && !(state.coverOffset && state.page === 1 && delta > 0)) ? 2 : 1;
    var raw = state.page + delta * mult;
    if (isDouble && state.coverOffset && delta < 0 && state.page === 2) { raw = 1; }
    if (raw > state.book.page_count && state.book.next_id) {
      var nextBook = findBookById(state.book.next_id);
      if (nextBook) { openReader(nextBook); return; }
    }
    if (raw < 1 && state.book.prev_id) {
      var prevBook = findBookById(state.book.prev_id);
      if (prevBook) { openReader(prevBook); return; }
    }
    var next = Math.max(1, Math.min(state.book.page_count, raw));
    if (next === state.page) { return; }
    if (state.book.format === 'epub') {
      state.pendingFlip = next > state.page ? 'fwd' : 'back';
    }
    state.page = next;
    renderReader();
  }

  function syncReaderUrl(bookId, pageNum, mode) {
    if (!window.history || !window.location) { return; }
    try {
      var params = new URLSearchParams(window.location.search);
      if (bookId) {
        params.set('read', bookId);
        if (pageNum && pageNum > 0) { params.set('page', String(pageNum)); }
        else { params.delete('page'); }
      } else {
        params.delete('read');
        params.delete('page');
      }
      var qs = params.toString();
      var nextUrl = window.location.pathname + (qs ? '?' + qs : '') + (window.location.hash || '');
      if (nextUrl === window.location.pathname + window.location.search + (window.location.hash || '')) { return; }
      if (mode === 'push') {
        window.history.pushState({ bookId: bookId || '' }, '', nextUrl);
      } else {
        window.history.replaceState({ bookId: bookId || '' }, '', nextUrl);
      }
    } catch (e) {}
  }

  function openReader(book, opts) {
    var options = opts || {};
    var switching = !!(state.book && state.book.id !== book.id);
    if (switching) { flushSaveProgress(); }
    state.book = book;
    var prog = book.progress;
    var urlPage = Number(options.page || 0);
    if (urlPage > 0) {
      state.page = Math.min(book.page_count, urlPage);
    } else {
      state.page = prog && prog.page_number > 0 ? Math.min(book.page_count, prog.page_number) : 1;
    }
    state.mode = (prog && prog.reading_mode) || 'single';
    state.direction = (prog && prog.direction) || (book.manga_hint ? 'rtl' : 'ltr');
    $('reader').hidden = false;
    $('reader').classList.remove('controls-hidden');
    document.documentElement.classList.add('reader-scroll-lock');
    toggleDrawer(false);
    toggleAppearancePopover(false);
    toggleSearchBar(false);
    setDrawerTab(book.format === 'epub' ? 'toc' : 'bookmarks');
    if (!options.fromUrl) {
      syncReaderUrl(book.id, state.page, switching ? 'replace' : 'push');
    }
    renderReader();
    fetchBookDetails(book);
  }

  var pdfReaderPromise = null;
  function ensurePdfReaderModule() {
    if (window.LiteJelly && window.LiteJelly.pdfReader) {
      return Promise.resolve(window.LiteJelly.pdfReader);
    }
    if (pdfReaderPromise) { return pdfReaderPromise; }
    pdfReaderPromise = new Promise(function (resolve, reject) {
      var s = document.createElement('script');
      s.src = '/static/pdf-reader.js';
      s.async = true;
      s.onload = function () {
        if (window.LiteJelly && window.LiteJelly.pdfReader) {
          resolve(window.LiteJelly.pdfReader);
        } else {
          pdfReaderPromise = null;
          reject(new Error('PDF reader failed to load'));
        }
      };
      s.onerror = function () {
        pdfReaderPromise = null;
        reject(new Error('PDF reader script unavailable'));
      };
      document.head.appendChild(s);
    });
    return pdfReaderPromise;
  }

  function closeReader(opts) {
    var options = opts || {};
    if (window.LiteJelly && window.LiteJelly.pdfReader) {
      window.LiteJelly.pdfReader.destroy();
    }
    flushSaveProgress();
    toggleDrawer(false);
    toggleAppearancePopover(false);
    toggleSearchBar(false);
    if (document.fullscreenElement && document.exitFullscreen) {
      try { document.exitFullscreen(); } catch (e) {}
    }
    $('reader').hidden = true;
    document.documentElement.classList.remove('reader-scroll-lock');
    state.book = null;
    if (!options.fromUrl) {
      syncReaderUrl('', 0, 'replace');
    }
    loadLibrary();
  }

  function loadLibrary() {
    fetch('/api/books/library', { credentials: 'same-origin' })
      .then(function (r) {
        if (r.status === 401) {
          $('books-gate').hidden = false;
          $('books-main').hidden = true;
          return null;
        }
        return r.json();
      })
      .then(function (data) {
        if (!data) { return; }
        state.items = data.items || [];
        state.series = data.series || [];
        state.continueReading = data.continue_reading || [];
        $('books-gate').hidden = true;
        $('books-main').hidden = false;
        syncGliders(true);
        $('books-counts').textContent =
          state.items.length + (state.items.length === 1 ? ' title' : ' titles') +
          ' \u00b7 ' + state.series.length + ' series' +
          (state.continueReading.length ? (' \u00b7 ' + state.continueReading.length + ' reading') : '');
        $('books-empty').hidden = state.items.length > 0;
        renderHub();
        if (!state.book && window.location && window.location.search) {
          try {
            var sp = new URLSearchParams(window.location.search);
            var readId = sp.get('read') || '';
            var readPage = parseInt(sp.get('page') || '0', 10) || 0;
            if (readId) {
              var targetBook = findBookById(readId);
              if (targetBook) { openReader(targetBook, { fromUrl: true, page: readPage }); }
            }
          } catch (e) {}
        }
      })
      .catch(function () { $('books-counts').textContent = 'Could not load books library.'; });
  }

  function loadSession() {
    fetch('/api/config', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (cfg) {
        if (cfg && $('nav-music')) { $('nav-music').hidden = !cfg.has_music; }
        var sh = shell();
        if (cfg && sh && sh.setServerFooter) { sh.setServerFooter(cfg.server_name || 'LiteJelly', cfg.version || ''); }
        syncGliders(true);
      })
      .catch(function () {});
    fetch('/api/auth/session', { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data && data.preferences) { applyTheme(data.preferences); }
        if (data && data.user) {
          var name = data.user.display_name || data.user.username || '';
          $('books-who-name').textContent = name;
          $('books-who-avatar').textContent = (name || '?').charAt(0).toUpperCase();
          $('books-who').hidden = false;
          if (window.LiteJelly && window.LiteJelly.shell && window.LiteJelly.shell.mountUserMenu) {
            window.LiteJelly.shell.mountUserMenu({ anchor: $('books-who'), user: data.user, isAdmin: !!data.is_admin });
          }
        }
        if (data && data.is_admin) { $('books-admin-link').hidden = false; }
      })
      .catch(function () {});
  }

  function rescanBooks() {
    var btn = $('books-rescan-btn');
    if (btn) {
      btn.disabled = true;
      btn.classList.add('is-spinning');
    }
    $('books-counts').textContent = 'Rescanning library\u2026';
    fetch('/api/rescan', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'Origin': window.location.origin },
      body: '{}'
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, data: d }; });
    }).then(function (res) {
      if (!res.ok) {
        $('books-counts').textContent = (res.data && res.data.error) || 'Could not rescan library.';
        if (btn) { btn.disabled = false; btn.classList.remove('is-spinning'); }
        return;
      }
      setTimeout(function () {
        loadLibrary();
        if (btn) { btn.disabled = false; btn.classList.remove('is-spinning'); }
      }, 1200);
    }).catch(function () {
      $('books-counts').textContent = 'Could not rescan library.';
      if (btn) { btn.disabled = false; btn.classList.remove('is-spinning'); }
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    initHeader();
    $('tab-all').addEventListener('click', function () { state.activeSeries = ''; setTab('all'); });
    $('tab-series').addEventListener('click', function () { setTab('series'); });
    if ($('tab-bookmarks')) { $('tab-bookmarks').addEventListener('click', function () { setTab('bookmarks'); }); }
    if ($('series-back-btn')) {
      $('series-back-btn').addEventListener('click', function () { state.activeSeries = ''; setTab('series'); });
    }
    if ($('books-rescan-btn')) { $('books-rescan-btn').addEventListener('click', rescanBooks); }
    $('books-search-form').addEventListener('submit', function (e) { e.preventDefault(); });
    $('books-search-input').addEventListener('input', function () {
      state.query = this.value.trim().toLowerCase();
      renderHub();
    });
    var fmtBar = $('books-format-chips');
    if (fmtBar) {
      fmtBar.addEventListener('click', function (ev) {
        var chip = ev.target.closest ? ev.target.closest('.books-filter-chip') : null;
        if (!chip) { return; }
        state.formatFilter = chip.getAttribute('data-bfmt') || 'all';
        var chips = fmtBar.querySelectorAll('.books-filter-chip');
        for (var i = 0; i < chips.length; i++) {
          var on = chips[i] === chip;
          chips[i].classList.toggle('is-active', on);
          chips[i].setAttribute('aria-pressed', on ? 'true' : 'false');
        }
        renderHub();
      });
    }
    if ($('books-sort')) {
      $('books-sort').addEventListener('change', function () {
        state.sortBy = this.value || 'recent';
        renderHub();
      });
    }

    $('reader-close').addEventListener('click', closeReader);
    $('reader-prev').addEventListener('click', function () { stepPage(-1); });
    $('reader-next').addEventListener('click', function () { stepPage(1); });
    $('reader-slider').addEventListener('input', function () {
      var nextPage = Number(this.value) || 1;
      if (state.book && state.book.format === 'epub' && nextPage !== state.page) {
        state.pendingFlip = nextPage > state.page ? 'fwd' : 'back';
      }
      state.page = nextPage;
      renderReader();
    });
    $('reader-mode').addEventListener('change', function () {
      state.mode = this.value;
      renderReader();
    });
    if ($('reader-fit')) {
      $('reader-fit').addEventListener('change', function () {
        state.fit = this.value;
        try { localStorage.setItem('litejelly_reader_fit', state.fit); } catch (e) {}
        renderReader();
      });
    }
    if ($('reader-font-dec')) {
      $('reader-font-dec').addEventListener('click', function () {
        state.fontSize = Math.max(13, state.fontSize - 2);
        try { localStorage.setItem('litejelly_reader_fs', String(state.fontSize)); } catch (e) {}
        applyReaderAppearance();
      });
    }
    if ($('reader-font-inc')) {
      $('reader-font-inc').addEventListener('click', function () {
        state.fontSize = Math.min(30, state.fontSize + 2);
        try { localStorage.setItem('litejelly_reader_fs', String(state.fontSize)); } catch (e) {}
        applyReaderAppearance();
      });
    }
    if ($('reader-appearance-btn')) {
      $('reader-appearance-btn').addEventListener('click', function () { toggleAppearancePopover(); });
    }
    document.querySelectorAll('[data-rsurface]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.readerSurface = btn.getAttribute('data-rsurface') === 'daylight' ? 'daylight' : 'obsidian';
        try { localStorage.setItem('litejelly_reader_surface', state.readerSurface); } catch (e) {}
        applyReaderAppearance();
      });
    });
    document.querySelectorAll('[data-rlayout]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var val = btn.getAttribute('data-rlayout');
        state.epubLayout = (val === 'single' || val === 'spread') ? val : 'auto';
        try { localStorage.setItem('litejelly_reader_layout', state.epubLayout); } catch (e) {}
        applyReaderAppearance();
      });
    });
    window.addEventListener('resize', function () {
      if (state.book && state.book.format === 'epub') {
        applyReaderAppearance();
      }
    });
    if ($('reader-search-btn')) {
      $('reader-search-btn').addEventListener('click', function () { toggleSearchBar(); });
    }
    if ($('reader-search-close')) {
      $('reader-search-close').addEventListener('click', function () { toggleSearchBar(false); });
    }
    if ($('reader-search-input')) {
      $('reader-search-input').addEventListener('input', function () { runChapterSearch(this.value); });
      $('reader-search-input').addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter') {
          ev.preventDefault();
          jumpSearchHit(state.searchIdx + (ev.shiftKey ? -1 : 1));
        } else if (ev.key === 'Escape') {
          ev.stopPropagation();
          toggleSearchBar(false);
        }
      });
    }
    if ($('reader-search-prev')) {
      $('reader-search-prev').addEventListener('click', function () { jumpSearchHit(state.searchIdx - 1); });
    }
    if ($('reader-search-next')) {
      $('reader-search-next').addEventListener('click', function () { jumpSearchHit(state.searchIdx + 1); });
    }
    if ($('reader-fullscreen-btn')) {
      $('reader-fullscreen-btn').addEventListener('click', function () {
        var r = $('reader');
        if (!document.fullscreenElement && r && r.requestFullscreen) {
          r.requestFullscreen().catch(function () {});
        } else if (document.exitFullscreen) {
          document.exitFullscreen().catch(function () {});
        }
      });
    }
    if ($('reader-prev-book')) {
      $('reader-prev-book').addEventListener('click', function () {
        var b = state.book && findBookById(state.book.prev_id);
        if (b) { openReader(b); }
      });
    }
    if ($('reader-next-book')) {
      $('reader-next-book').addEventListener('click', function () {
        var b = state.book && findBookById(state.book.next_id);
        if (b) { openReader(b); }
      });
    }
    $('reader-dir').addEventListener('click', function () {
      state.direction = state.direction === 'rtl' ? 'ltr' : 'rtl';
      renderReader();
    });
    if ($('reader-cover-offset')) {
      $('reader-cover-offset').addEventListener('click', function () {
        state.coverOffset = !state.coverOffset;
        try { localStorage.setItem('litejelly_reader_cover_offset', state.coverOffset ? '1' : '0'); } catch (e) {}
        renderReader();
      });
    }
    if ($('reader-bookmark-btn')) {
      $('reader-bookmark-btn').addEventListener('click', toggleBookmark);
    }
    if ($('reader-drawer-btn')) {
      $('reader-drawer-btn').addEventListener('click', function () { toggleDrawer(); });
    }
    if ($('reader-drawer-close')) {
      $('reader-drawer-close').addEventListener('click', function () { toggleDrawer(false); });
    }
    if ($('drawer-tab-bookmarks')) {
      $('drawer-tab-bookmarks').addEventListener('click', function () { setDrawerTab('bookmarks'); });
    }
    if ($('drawer-tab-toc')) {
      $('drawer-tab-toc').addEventListener('click', function () { setDrawerTab('toc'); });
    }
    var chromeTimer = null;
    function toggleReaderControls() {
      var r = $('reader');
      var hiddenNow = r.classList.toggle('controls-hidden');
      if (hiddenNow) {
        toggleDrawer(false);
        toggleAppearancePopover(false);
        toggleSearchBar(false);
      }
      if (state.book && state.book.format === 'epub' && resolveEpubLayout() === 'spread') {
        if (chromeTimer) { clearTimeout(chromeTimer); }
        chromeTimer = setTimeout(function () {
          chromeTimer = null;
          paginateEpubSpread(true);
        }, 280);
      }
    }

    $('tap-left').addEventListener('click', function () { stepPage(state.direction === 'rtl' ? 1 : -1); });
    $('tap-right').addEventListener('click', function () { stepPage(state.direction === 'rtl' ? -1 : 1); });
    $('tap-center').addEventListener('click', toggleReaderControls);
    if ($('reader-stage')) {
      $('reader-stage').addEventListener('click', function (e) {
        if (!state.book || state.book.format !== 'epub') { return; }
        if (e.target && e.target.closest && e.target.closest('button, a, input, select, mark')) { return; }
        var sel = window.getSelection && window.getSelection();
        if (sel && String(sel).trim()) { return; }
        var targetBook = document.querySelector('.reader-epub-body') || $('reader-stage');
        var rect = targetBook.getBoundingClientRect();
        var edgePx = Math.min(48, Math.max(28, rect.width * 0.06));
        if (e.clientX <= rect.left + edgePx) {
          stepPage(-1);
        } else if (e.clientX >= rect.right - edgePx) {
          stepPage(1);
        } else {
          toggleReaderControls();
        }
      });
    }
    document.addEventListener('keydown', function (e) {
      if ($('reader').hidden) { return; }
      if (e.target && e.target.id === 'reader-search-input') { return; }
      if (e.key === 'Escape') {
        if ($('reader-search-bar') && !$('reader-search-bar').hidden) { toggleSearchBar(false); return; }
        if ($('reader-appearance-pop') && !$('reader-appearance-pop').hidden) { toggleAppearancePopover(false); return; }
        if ($('reader-drawer') && !$('reader-drawer').hidden) { toggleDrawer(false); return; }
        closeReader();
      }
      else if (e.key === 'ArrowRight') { stepPage(state.direction === 'rtl' ? -1 : 1); }
      else if (e.key === 'ArrowLeft') { stepPage(state.direction === 'rtl' ? 1 : -1); }
    });
    // Horizontal touch swipe page turns in CBZ/EPUB modes (disabled in webtoon/PDF).
    var swipeX = null;
    var swipeY = null;
    var stageEl = $('reader-stage');
    if (stageEl) {
      stageEl.addEventListener('touchstart', function (e) {
        if (!state.book || (state.book.format !== 'epub' && state.mode === 'webtoon')) { swipeX = null; return; }
        if (e.touches && e.touches.length === 1) {
          swipeX = e.touches[0].clientX;
          swipeY = e.touches[0].clientY;
        }
      }, { passive: true });
      stageEl.addEventListener('touchend', function (e) {
        if (swipeX === null || !e.changedTouches || !e.changedTouches.length) { return; }
        var dx = e.changedTouches[0].clientX - swipeX;
        var dy = e.changedTouches[0].clientY - swipeY;
        swipeX = null;
        swipeY = null;
        if (Math.abs(dx) > 44 && Math.abs(dx) > Math.abs(dy) * 1.25) {
          var forward = dx < 0;
          stepPage(state.direction === 'rtl' ? (forward ? -1 : 1) : (forward ? 1 : -1));
        }
      }, { passive: true });
    }

    window.addEventListener('popstate', function () {
      try {
        var sp = new URLSearchParams(window.location.search);
        var readId = sp.get('read') || '';
        var readPage = parseInt(sp.get('page') || '0', 10) || 0;
        if (!readId) {
          if (state.book) { closeReader({ fromUrl: true }); }
          return;
        }
        var target = findBookById(readId);
        if (target && (!state.book || state.book.id !== target.id || (readPage && state.page !== readPage))) {
          openReader(target, { fromUrl: true, page: readPage });
        }
      } catch (e) {}
    });

    loadSession();
    loadLibrary();
  });
})();
