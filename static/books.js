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

  function glide(host, instant) {
    if (!host) { return; }
    host.classList.add('pill-glider-host');
    var g = null;
    for (var i = 0; i < host.children.length; i++) {
      if (host.children[i].classList.contains('pill-glider')) { g = host.children[i]; }
    }
    if (!g) {
      g = document.createElement('span');
      g.className = 'pill-glider';
      g.setAttribute('aria-hidden', 'true');
      host.insertBefore(g, host.firstChild);
    }
    var active = host.querySelector('.active');
    if (!active || active.hidden || !active.offsetWidth || !host.getClientRects().length) {
      g.style.opacity = '0';
      return;
    }
    var snap = instant || !g.getAttribute('data-ready');
    if (snap) { g.style.transition = 'none'; }
    g.style.width = active.offsetWidth + 'px';
    g.style.height = active.offsetHeight + 'px';
    g.style.transform = 'translate3d(' + active.offsetLeft + 'px,' + active.offsetTop + 'px,0)';
    g.style.opacity = '1';
    if (snap) {
      void g.offsetWidth;
      g.style.transition = '';
      g.setAttribute('data-ready', '1');
    }
  }

  function syncGliders(instant) {
    glide($('main-nav'), instant);
    var segs = document.querySelectorAll('.books-seg');
    for (var i = 0; i < segs.length; i++) { glide(segs[i], instant); }
  }

  function initHeader() {
    var cats = [];
    try { cats = JSON.parse(sessionStorage.getItem('lj_nav') || '[]') || []; } catch (e) { cats = []; }
    var links = document.querySelectorAll('#main-nav .nav-link[data-category]');
    for (var i = 0; i < links.length; i++) {
      var key = links[i].getAttribute('data-category');
      if (key !== 'all') { links[i].hidden = cats.indexOf(key) === -1; }
    }
    syncGliders(true);
    window.addEventListener('resize', function () { syncGliders(true); });
    window.addEventListener('pageshow', function () {
      document.body.classList.remove('is-leaving');
      syncGliders(true);
    });
    if ('onpagereveal' in window) { return; }
    $('main-nav').addEventListener('click', function (ev) {
      var link = ev.target.closest ? ev.target.closest('a.nav-link') : null;
      if (!link || link.classList.contains('active') || ev.ctrlKey || ev.metaKey || ev.shiftKey) { return; }
      ev.preventDefault();
      var current = document.querySelector('#main-nav .nav-link.active');
      if (current) { current.classList.remove('active'); }
      link.classList.add('active');
      glide($('main-nav'));
      document.body.classList.add('is-leaving');
      setTimeout(function () { window.location.href = link.href; }, 180);
    });
  }

  function applyTheme(prefs) {
    var html = document.documentElement;
    var p = prefs || {};
    var theme = p.theme || '';
    var seed = p.seed || '';
    var accent = p.accent || '';
    if (!theme) {
      try { theme = localStorage.getItem('litejelly_theme') || ''; } catch (e) {}
    }
    if (!seed) {
      try { seed = localStorage.getItem('litejelly_seed') || ''; } catch (e) {}
    }
    if (theme) { html.setAttribute('data-theme', theme); }
    if (seed) { html.setAttribute('data-seed', seed); }
    if (accent && /^#[0-9a-fA-F]{6}$/.test(accent)) {
      html.style.setProperty('--accent', accent);
    }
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
    syncGliders(false);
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
        syncGliders(true);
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
    if ($('books-rescan-btn')) { $('books-rescan-btn').addEventListener('click', rescanBooks); }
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
