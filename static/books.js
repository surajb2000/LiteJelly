/* LiteJelly Books & Comics hub and CBZ manga/comic reader (DOM APIs only). */
(function () {
  'use strict';

  var state = {
    items: [],
    series: [],
    continueReading: [],
    query: '',
    tab: 'all',
    activeSeries: '',
    book: null,
    page: 1,
    mode: 'single', // single | double | webtoon
    direction: 'ltr' // ltr | rtl
  };
  var saveTimer = null;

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

  function applyTheme(prefs) {
    if (!prefs) { return; }
    if (prefs.theme) { document.documentElement.setAttribute('data-theme', prefs.theme); }
    if (prefs.accent) { document.documentElement.setAttribute('data-accent', prefs.accent); }
  }

  function matchesQuery(text) {
    if (!state.query) { return true; }
    return String(text || '').toLowerCase().indexOf(state.query) !== -1;
  }

  function buildCover(bookId, title, progress) {
    var box = document.createElement('div');
    box.className = 'book-cover';
    var img = document.createElement('img');
    img.src = coverUrl(bookId);
    img.alt = '';
    img.loading = 'lazy';
    img.onerror = function () {
      clear(box);
      box.appendChild(document.createTextNode((title || '?').charAt(0).toUpperCase()));
    };
    box.appendChild(img);
    if (progress && progress.finished) {
      var badge = document.createElement('span');
      badge.className = 'book-badge';
      badge.setAttribute('aria-label', 'Finished');
      badge.appendChild(document.createTextNode('\u2713'));
      box.appendChild(badge);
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
    card.appendChild(buildCover(book.id, book.title, book.progress));
    var title = document.createElement('div');
    title.className = 'book-title';
    title.appendChild(document.createTextNode(book.title));
    var sub = document.createElement('div');
    sub.className = 'book-sub';
    var prog = book.progress;
    sub.appendChild(document.createTextNode(
      prog && prog.page_number > 0
        ? ('Page ' + prog.page_number + ' / ' + book.page_count)
        : (book.page_count + ' pages')
    ));
    card.appendChild(title);
    card.appendChild(sub);
    card.addEventListener('click', function () { openReader(book); });
    return card;
  }

  function renderHub() {
    var cont = $('continue-grid');
    clear(cont);
    var showCont = state.continueReading.length > 0 && !state.query && !state.activeSeries;
    $('continue-section').hidden = !showCont;
    if (showCont) {
      state.continueReading.forEach(function (b) { cont.appendChild(renderBookCard(b)); });
    }

    var grid = $('books-grid');
    clear(grid);
    var filtered = state.items.filter(function (b) {
      if (state.activeSeries && b.series.toLowerCase() !== state.activeSeries.toLowerCase()) { return false; }
      return matchesQuery(b.title) || matchesQuery(b.series) || matchesQuery(b.author);
    });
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

  function setTab(tab) {
    state.tab = tab;
    if (tab === 'series') { state.activeSeries = ''; }
    ['all', 'series'].forEach(function (name) {
      var active = name === tab;
      var btn = $('tab-' + name);
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      $('panel-' + name).hidden = !active;
    });
    renderHub();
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

  function scheduleSaveProgress() {
    if (!state.book) { return; }
    if (saveTimer) { clearTimeout(saveTimer); }
    var book = state.book;
    var page = state.page;
    var mode = state.mode;
    var direction = state.direction;
    saveTimer = setTimeout(function () {
      saveTimer = null;
      fetch('/api/books/progress', {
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
    }, 350);
  }

  function renderReader() {
    var book = state.book;
    if (!book) { return; }
    var reader = $('reader');
    reader.classList.toggle('mode-double', state.mode === 'double');
    reader.classList.toggle('mode-webtoon', state.mode === 'webtoon');
    $('reader-title').textContent = book.title;
    $('reader-page-label').textContent = 'Page ' + state.page + ' / ' + book.page_count;
    $('reader-mode').value = state.mode;
    $('reader-dir').textContent = state.direction.toUpperCase();
    var slider = $('reader-slider');
    slider.max = String(book.page_count);
    slider.value = String(state.page);

    var container = $('reader-pages');
    clear(container);
    if (state.mode === 'webtoon') {
      for (var p = 1; p <= book.page_count; p++) {
        var wi = document.createElement('img');
        wi.src = pageUrl(book.id, p);
        wi.alt = 'Page ' + p;
        wi.loading = p <= 3 ? 'eager' : 'lazy';
        container.appendChild(wi);
      }
    } else if (state.mode === 'double' && state.page < book.page_count) {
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
    var mult = state.mode === 'double' ? 2 : 1;
    var next = Math.max(1, Math.min(state.book.page_count, state.page + delta * mult));
    if (next === state.page) { return; }
    state.page = next;
    renderReader();
  }

  function openReader(book) {
    state.book = book;
    var prog = book.progress;
    state.page = prog && prog.page_number > 0 ? Math.min(book.page_count, prog.page_number) : 1;
    state.mode = (prog && prog.reading_mode) || 'single';
    state.direction = (prog && prog.direction) || (book.manga_hint ? 'rtl' : 'ltr');
    $('reader').hidden = false;
    $('reader').classList.remove('controls-hidden');
    renderReader();
  }

  function closeReader() {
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
        $('books-counts').textContent =
          state.items.length + (state.items.length === 1 ? ' item' : ' items') +
          ' \u00b7 ' + state.series.length + ' series';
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
      })
      .catch(function () {});
    fetch('/api/auth/session', { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data && data.user) {
          var name = data.user.display_name || data.user.username || '';
          $('books-who-name').textContent = name;
          $('books-who-avatar').textContent = (name || '?').charAt(0).toUpperCase();
          $('books-who').hidden = false;
        }
        if (data && data.is_admin) { $('books-admin-link').hidden = false; }
      })
      .catch(function () {});
    fetch('/api/auth/preferences', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) { if (data && data.preferences) { applyTheme(data.preferences); } })
      .catch(function () {});
  }

  document.addEventListener('DOMContentLoaded', function () {
    $('tab-all').addEventListener('click', function () { state.activeSeries = ''; setTab('all'); });
    $('tab-series').addEventListener('click', function () { setTab('series'); });
    $('books-search-form').addEventListener('submit', function (e) { e.preventDefault(); });
    $('books-search-input').addEventListener('input', function () {
      state.query = this.value.trim().toLowerCase();
      renderHub();
    });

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
    $('reader-dir').addEventListener('click', function () {
      state.direction = state.direction === 'rtl' ? 'ltr' : 'rtl';
      renderReader();
    });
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

    loadSession();
    loadLibrary();
  });
})();
