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
    coverOffset: false,
    bookmarks: [],
    toc: [],
    drawerTab: 'bookmarks',
    direction: 'ltr' // ltr | rtl
  };
  var saveTimer = null;

  try {
    var savedFit = localStorage.getItem('litejelly_reader_fit');
    if (savedFit === 'screen' || savedFit === 'width' || savedFit === 'orig') { state.fit = savedFit; }
    var savedFs = parseInt(localStorage.getItem('litejelly_reader_fs') || '18', 10);
    if (savedFs >= 13 && savedFs <= 30) { state.fontSize = savedFs; }
    state.coverOffset = localStorage.getItem('litejelly_reader_cover_offset') === '1';
  } catch (e) {}

  function $(id) { return document.getElementById(id); }

  function clear(node) {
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
      sub.appendChild(document.createTextNode(prog && prog.finished ? 'Finished PDF' : 'PDF Document'));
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

  function renderEpubChapter(book, chapterNum, container) {
    var article = document.createElement('article');
    article.className = 'reader-epub-body';
    article.style.fontSize = state.fontSize + 'px';
    var loading = document.createElement('p');
    loading.className = 'books-muted';
    loading.appendChild(document.createTextNode('Loading chapter\u2026'));
    article.appendChild(loading);
    container.appendChild(article);

    fetch('/api/books/epub/chapter?id=' + encodeURIComponent(book.id) + '&chapter=' + encodeURIComponent(chapterNum), {
      credentials: 'same-origin'
    }).then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
      if (!state.book || state.book.id !== book.id || state.page !== chapterNum) { return; }
      clear(article);
      if (!data || !data.blocks || !data.blocks.length) {
        var empty = document.createElement('p');
        empty.className = 'books-muted';
        empty.appendChild(document.createTextNode('Empty chapter.'));
        article.appendChild(empty);
        return;
      }
      data.blocks.forEach(function (block) {
        var el;
        if (block.type === 'hr') {
          el = document.createElement('hr');
        } else if (block.type === 'h') {
          el = document.createElement('h2');
          el.appendChild(document.createTextNode(block.text || ''));
        } else if (block.type === 'quote') {
          el = document.createElement('blockquote');
          el.appendChild(document.createTextNode(block.text || ''));
        } else {
          el = document.createElement('p');
          el.appendChild(document.createTextNode(block.text || ''));
        }
        article.appendChild(el);
      });
      $('reader-stage').scrollTop = 0;
    }).catch(function () {
      clear(article);
      var err = document.createElement('p');
      err.className = 'books-muted';
      err.appendChild(document.createTextNode('Could not load chapter.'));
      article.appendChild(err);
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
    var isPdf = state.book && state.book.format === 'pdf';
    btn.hidden = !state.book || isPdf;
    var active = !!findBookmarkForPage(state.page);
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    btn.textContent = active ? '\u2605' : '\u2606';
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
        btn.appendChild(document.createTextNode(entry.title || ('Chapter ' + entry.chapter)));
        btn.addEventListener('click', function () {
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
    if (open) { renderDrawer(); }
  }

  function fetchBookDetails(book) {
    state.bookmarks = [];
    state.toc = [];
    syncBookmarkButton();
    if (!book || book.format === 'pdf') { return; }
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
    if (!state.book || state.book.format === 'pdf') { return; }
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
    var isPdf = book.format === 'pdf';
    var reader = $('reader');
    reader.classList.toggle('is-epub', isEpub);
    reader.classList.toggle('is-pdf', isPdf);
    reader.classList.toggle('mode-double', !isEpub && !isPdf && state.mode === 'double');
    reader.classList.toggle('mode-webtoon', !isEpub && !isPdf && state.mode === 'webtoon');
    reader.classList.toggle('fit-width', !isEpub && !isPdf && state.fit === 'width');
    reader.classList.toggle('fit-orig', !isEpub && !isPdf && state.fit === 'orig');
    $('reader-title').textContent = book.title;
    $('reader-page-label').textContent = isPdf ? 'PDF Document' : ((isEpub ? 'Chapter ' : 'Page ') + state.page + ' / ' + book.page_count);
    $('reader-mode').hidden = isEpub || isPdf;
    $('reader-dir').hidden = isEpub || isPdf;
    if ($('reader-fit')) {
      $('reader-fit').hidden = isEpub || isPdf || state.mode === 'webtoon';
      $('reader-fit').value = state.fit;
    }
    if ($('reader-cover-offset')) {
      $('reader-cover-offset').hidden = isEpub || isPdf || state.mode !== 'double';
      $('reader-cover-offset').setAttribute('aria-pressed', state.coverOffset ? 'true' : 'false');
    }
    if ($('reader-font-dec')) { $('reader-font-dec').hidden = !isEpub; }
    if ($('reader-font-inc')) { $('reader-font-inc').hidden = !isEpub; }
    if ($('reader-drawer-btn')) { $('reader-drawer-btn').hidden = isPdf; }
    if ($('reader-download')) {
      $('reader-download').href = '/media/book/file?id=' + encodeURIComponent(book.id) + '&download=1';
    }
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
    clear(container);
    if (isPdf) {
      var frame = document.createElement('iframe');
      frame.className = 'reader-pdf-frame';
      frame.src = '/media/book/file?id=' + encodeURIComponent(book.id);
      frame.title = book.title;
      container.appendChild(frame);
      persistProgress(book, 1, 'single', 'ltr');
      return;
    }
    if (isEpub) {
      renderEpubChapter(book, state.page, container);
    } else if (state.mode === 'webtoon') {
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
    if (!state.book || state.book.format === 'pdf') { return; }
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
    state.page = next;
    renderReader();
  }

  function openReader(book) {
    if (state.book && state.book.id !== book.id) { flushSaveProgress(); }
    state.book = book;
    var prog = book.progress;
    state.page = prog && prog.page_number > 0 ? Math.min(book.page_count, prog.page_number) : 1;
    state.mode = (prog && prog.reading_mode) || 'single';
    state.direction = (prog && prog.direction) || (book.manga_hint ? 'rtl' : 'ltr');
    $('reader').hidden = false;
    $('reader').classList.remove('controls-hidden');
    toggleDrawer(false);
    setDrawerTab(book.format === 'epub' ? 'toc' : 'bookmarks');
    renderReader();
    fetchBookDetails(book);
  }

  function closeReader() {
    flushSaveProgress();
    toggleDrawer(false);
    $('reader').hidden = true;
    state.book = null;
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
      state.page = Number(this.value) || 1;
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
        var body = document.querySelector('.reader-epub-body');
        if (body) { body.style.fontSize = state.fontSize + 'px'; }
      });
    }
    if ($('reader-font-inc')) {
      $('reader-font-inc').addEventListener('click', function () {
        state.fontSize = Math.min(30, state.fontSize + 2);
        try { localStorage.setItem('litejelly_reader_fs', String(state.fontSize)); } catch (e) {}
        var body = document.querySelector('.reader-epub-body');
        if (body) { body.style.fontSize = state.fontSize + 'px'; }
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
    $('tap-left').addEventListener('click', function () { stepPage(state.direction === 'rtl' ? 1 : -1); });
    $('tap-right').addEventListener('click', function () { stepPage(state.direction === 'rtl' ? -1 : 1); });
    $('tap-center').addEventListener('click', function () {
      $('reader').classList.toggle('controls-hidden');
    });
    document.addEventListener('keydown', function (e) {
      if ($('reader').hidden) { return; }
      if (e.key === 'Escape') { closeReader(); }
      else if (e.key === 'ArrowRight') { stepPage(state.direction === 'rtl' ? -1 : 1); }
      else if (e.key === 'ArrowLeft') { stepPage(state.direction === 'rtl' ? 1 : -1); }
    });
    // Horizontal touch swipe page turns in CBZ/EPUB modes (disabled in webtoon/PDF).
    var swipeX = null;
    var swipeY = null;
    var stageEl = $('reader-stage');
    if (stageEl) {
      stageEl.addEventListener('touchstart', function (e) {
        if (!state.book || state.book.format === 'pdf' || state.mode === 'webtoon') { swipeX = null; return; }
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
        if (Math.abs(dx) > 56 && Math.abs(dx) > Math.abs(dy) * 1.4) {
          var forward = dx < 0;
          stepPage(state.direction === 'rtl' ? (forward ? -1 : 1) : (forward ? 1 : -1));
        }
      }, { passive: true });
    }

    loadSession();
    loadLibrary();
  });
})();
