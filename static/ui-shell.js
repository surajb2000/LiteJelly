/* Shared UI shell helpers reused across /, /music, /books, /extensions, /user, and /admin. */
(function () {
  'use strict';

  var SEED_HEX = {
    sky: '#38bdf8',
    amber: '#f59e0b',
    rose: '#fb7185',
    emerald: '#34d399',
    violet: '#a78bfa',
    cobalt: '#60a5fa'
  };
  var THEME_BG = {
    obsidian: '#0f1418',
    oled: '#000000',
    slate: '#121923',
    daylight: '#f5faff'
  };

  function parseHexRgb(hex) {
    if (typeof hex !== 'string') return null;
    var clean = hex.trim();
    if (!/^#[0-9a-fA-F]{6}$/.test(clean)) return null;
    return {
      r: parseInt(clean.slice(1, 3), 16),
      g: parseInt(clean.slice(3, 5), 16),
      b: parseInt(clean.slice(5, 7), 16)
    };
  }

  function syncThemeColorMeta(surface) {
    var meta = document.querySelector('meta[name="theme-color"]');
    if (!meta) return;
    meta.setAttribute('content', THEME_BG[surface] || THEME_BG.obsidian);
  }

  function applyTheme(prefs, persist) {
    var html = document.documentElement;
    var p = (prefs && typeof prefs === 'object') ? prefs : {};
    var theme = p.theme || p.surface || '';
    var seed = p.seed || '';
    var custom = p.custom || p.accent || '';
    if (!theme) {
      try { theme = localStorage.getItem('litejelly_theme') || 'obsidian'; } catch (e) { theme = 'obsidian'; }
    }
    if (!seed) {
      try { seed = localStorage.getItem('litejelly_seed') || 'sky'; } catch (e) { seed = 'sky'; }
    }
    if (!custom && seed === 'custom') {
      try { custom = localStorage.getItem('litejelly_custom_accent') || ''; } catch (e) { custom = ''; }
    }

    html.classList.add('lj-theme-switching');
    html.setAttribute('data-theme', theme);
    if (seed === 'sky') html.removeAttribute('data-seed');
    else html.setAttribute('data-seed', seed);

    var rgb = (seed === 'custom' || (!SEED_HEX[seed] && custom)) ? parseHexRgb(custom) : null;
    if (rgb) {
      var luma = (0.299 * rgb.r + 0.587 * rgb.g + 0.114 * rgb.b) / 255;
      html.style.setProperty('--accent', custom.trim());
      html.style.setProperty('--accent-secondary', custom.trim());
      html.style.setProperty('--accent-ink', luma > 0.55 ? '#04121f' : '#ffffff');
      html.style.setProperty('--accent-glow', 'rgba(' + rgb.r + ',' + rgb.g + ',' + rgb.b + ',0.32)');
      html.style.setProperty('--accent-tint', 'rgba(' + rgb.r + ',' + rgb.g + ',' + rgb.b + ',0.14)');
      html.style.setProperty('--accent-specular', 'rgba(' + rgb.r + ',' + rgb.g + ',' + rgb.b + ',0.58)');
    } else {
      html.style.removeProperty('--accent');
      html.style.removeProperty('--accent-secondary');
      html.style.removeProperty('--accent-ink');
      html.style.removeProperty('--accent-glow');
      html.style.removeProperty('--accent-tint');
      html.style.removeProperty('--accent-specular');
    }

    syncThemeColorMeta(theme);

    if (persist) {
      try {
        localStorage.setItem('litejelly_theme', theme);
        localStorage.setItem('litejelly_seed', seed);
        if (custom) localStorage.setItem('litejelly_custom_accent', custom);
      } catch (e) {}
    }

    void html.offsetWidth;
    requestAnimationFrame(function () { html.classList.remove('lj-theme-switching'); });
    return { surface: theme, seed: seed, custom: custom };
  }

  function detectProfile() {
    var params = null;
    try { params = new URLSearchParams(window.location.search); } catch (e) {}
    var forced = params ? (params.get('ui') || '').toLowerCase() : '';
    if (forced === 'tv' || forced === 'phone' || forced === 'desktop') return forced;
    var w = window.innerWidth || document.documentElement.clientWidth || 1280;
    if (w <= 640) return 'phone';
    var noHover = false;
    try {
      noHover = !!(window.matchMedia && window.matchMedia('(hover: none)').matches &&
        !window.matchMedia('(pointer: coarse)').matches);
    } catch (e) {}
    if (w >= 960 && noHover) return 'tv';
    return 'desktop';
  }

  function syncProfile() {
    var p = detectProfile();
    if (document.documentElement.getAttribute('data-profile') !== p) {
      document.documentElement.setAttribute('data-profile', p);
    }
    return p;
  }

  function glidePill(host, activeEl, instant) {
    if (!host) return;
    host.classList.add('pill-glider-host');
    var g = null;
    for (var i = 0; i < host.children.length; i++) {
      if (host.children[i].classList.contains('pill-glider')) { g = host.children[i]; break; }
    }
    if (!g) {
      g = document.createElement('span');
      g.className = 'pill-glider';
      g.setAttribute('aria-hidden', 'true');
      host.insertBefore(g, host.firstChild);
    }
    var active = activeEl || host.querySelector('.active, [aria-selected="true"], [aria-current="page"]');
    if (!active || active.hidden || active.classList.contains('hidden') || host.classList.contains('hidden') || !active.offsetWidth || !host.getClientRects().length) {
      g.style.opacity = '0';
      return;
    }
    var snap = instant || !g.getAttribute('data-ready');
    if (snap) g.style.transition = 'none';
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

  function syncGliders(selector, instant) {
    glidePill(document.getElementById('main-nav'), null, instant);
    if (!selector) return;
    var segs = document.querySelectorAll(selector);
    for (var i = 0; i < segs.length; i++) {
      glidePill(segs[i], null, instant);
    }
  }

  function initHeaderNav(opts) {
    var options = opts || {};
    var activeHref = options.activeHref || '';
    var segSelector = options.segSelector || '';
    syncProfile();
    var cats = [];
    try { cats = JSON.parse(sessionStorage.getItem('lj_nav') || '[]') || []; } catch (e) { cats = []; }
    var links = document.querySelectorAll('#main-nav .nav-link[data-category]');
    for (var i = 0; i < links.length; i++) {
      var key = links[i].getAttribute('data-category');
      if (key !== 'all') links[i].hidden = cats.indexOf(key) === -1;
    }
    syncGliders(segSelector, true);
    var mainNavEl = document.getElementById('main-nav');
    if (mainNavEl && typeof window.ResizeObserver === 'function') {
      var navRo = new window.ResizeObserver(function () {
        syncGliders(segSelector, true);
      });
      navRo.observe(mainNavEl);
    }
    window.addEventListener('resize', function () {
      syncProfile();
      syncGliders(segSelector, true);
    });
    window.addEventListener('pageshow', function () {
      document.body.classList.remove('is-leaving');
      if (activeHref) {
        var nav = document.querySelectorAll('#main-nav .nav-link');
        for (var j = 0; j < nav.length; j++) {
          nav[j].classList.toggle('active', nav[j].getAttribute('href') === activeHref);
        }
      }
      syncGliders(segSelector, true);
    });
    var navEl = document.getElementById('main-nav');
    if (!navEl || ('onpagereveal' in window)) return;
    navEl.addEventListener('click', function (ev) {
      var link = ev.target.closest ? ev.target.closest('a.nav-link') : null;
      if (!link || link.classList.contains('active') || ev.ctrlKey || ev.metaKey || ev.shiftKey) return;
      ev.preventDefault();
      var current = document.querySelector('#main-nav .nav-link.active');
      if (current) current.classList.remove('active');
      link.classList.add('active');
      glidePill(navEl, link, false);
      document.body.classList.add('is-leaving');
      setTimeout(function () { window.location.href = link.href; }, 180);
    });
  }

  function formatTime(sec) {
    var num = Number(sec);
    if (!isFinite(num) || num < 0) return '0:00';
    var total = Math.max(0, Math.floor(num));
    var h = Math.floor(total / 3600);
    var m = Math.floor((total % 3600) / 60);
    var s = total % 60;
    if (h > 0) return h + ':' + (m < 10 ? '0' : '') + m + ':' + (s < 10 ? '0' : '') + s;
    return m + ':' + (s < 10 ? '0' : '') + s;
  }

  function nearestFocusable(from, targets, key) {
    var base = from.getBoundingClientRect();
    var fromX = base.left + base.width / 2;
    var fromY = base.top + base.height / 2;
    var horizontal = key === 'ArrowLeft' || key === 'ArrowRight';
    var sign = (key === 'ArrowLeft' || key === 'ArrowUp') ? -1 : 1;
    var best = null;
    var bestScore = Infinity;
    for (var i = 0; i < targets.length; i++) {
      var node = targets[i];
      if (node === from) continue;
      var rect = node.getBoundingClientRect();
      if (!rect.width || !rect.height) continue;
      var along = horizontal ? (rect.left + rect.width / 2 - fromX) : (rect.top + rect.height / 2 - fromY);
      var across = horizontal ? (rect.top + rect.height / 2 - fromY) : (rect.left + rect.width / 2 - fromX);
      if (along * sign < 6) continue;
      var score = Math.abs(along) + Math.abs(across) * 3;
      if (score < bestScore) { bestScore = score; best = node; }
    }
    return best;
  }

  function installSpatialNav(rootSelector) {
    document.addEventListener('keydown', function (ev) {
      if (ev.key !== 'ArrowUp' && ev.key !== 'ArrowDown' && ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
      var active = document.activeElement;
      if (!active) return;
      var tag = (active.tagName || '').toUpperCase();
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      var scope = rootSelector ? document.querySelector(rootSelector) : document.body;
      if (!scope || !scope.contains(active)) return;
      var list = Array.prototype.filter.call(
        scope.querySelectorAll('button:not([disabled]), a[href], [tabindex="0"]'),
        function (n) { return !n.hidden && n.offsetParent !== null; }
      );
      var next = nearestFocusable(active, list, ev.key);
      if (next) {
        ev.preventDefault();
        next.focus();
        try { next.scrollIntoView({ block: 'nearest' }); } catch (e) {}
      }
    });
  }

  function setServerFooter(name, version) {
    var label = (name || 'LiteJelly') + (version ? (' v' + version) : '');
    var nodes = document.querySelectorAll('[data-lj-version]');
    for (var i = 0; i < nodes.length; i++) {
      nodes[i].textContent = label;
    }
    return label;
  }

  function clear(n) { while (n && n.firstChild) n.removeChild(n.firstChild); }
  function setText(n, v) { if (n) n.textContent = v == null ? '' : String(v); }
  function apiReq(url, opts) {
    return fetch(url, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, status: r.status, data: d }; });
    });
  }
  function apiGet(url) { return apiReq(url, { credentials: 'same-origin' }); }
  /* Viewer-scoped JSON POST (X-LiteJelly-Request). Admin writes in admin.js must keep X-LiteJelly-Admin. */
  function apiPost(url, body) {
    return apiReq(url, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-LiteJelly-Request': '1' }, body: JSON.stringify(body || {}) });
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.shell = {
    SEED_HEX: SEED_HEX,
    parseHexRgb: parseHexRgb,
    applyTheme: applyTheme,
    detectProfile: detectProfile,
    syncProfile: syncProfile,
    glidePill: glidePill,
    syncGliders: syncGliders,
    initHeaderNav: initHeaderNav,
    formatTime: formatTime,
    installSpatialNav: installSpatialNav,
    setServerFooter: setServerFooter,
    clear: clear,
    setText: setText,
    apiGet: apiGet,
    apiPost: apiPost
  };
})();
