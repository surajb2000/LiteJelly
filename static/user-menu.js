/* Shared #user-menu dropdown for /music, /books, and /extensions (zero innerHTML). */
(function () {
  'use strict';

  function mkSvg(paths) {
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('width', '16');
    svg.setAttribute('height', '16');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('aria-hidden', 'true');
    for (var i = 0; i < paths.length; i++) {
      var spec = paths[i];
      var el = document.createElementNS(ns, spec[0]);
      var attrs = spec[1];
      for (var k in attrs) {
        if (Object.prototype.hasOwnProperty.call(attrs, k)) el.setAttribute(k, attrs[k]);
      }
      svg.appendChild(el);
    }
    return svg;
  }

  function mountUserMenu(opts) {
    var o = opts || {};
    var anchor = o.anchor;
    var user = o.user;
    if (!anchor || !user) return null;
    if (anchor.dataset.ljMenuMounted === '1') return null;
    anchor.dataset.ljMenuMounted = '1';

    var wrap = anchor.parentElement;
    if (!wrap || !wrap.classList.contains('user-menu-wrap')) {
      wrap = document.createElement('div');
      wrap.className = 'user-menu-wrap';
      anchor.parentNode.insertBefore(wrap, anchor);
      wrap.appendChild(anchor);
    }

    var name = user.display_name || user.username || 'User';
    var isAdmin = !!(o.isAdmin || user.role === 'admin');
    var sub = user.username ? ('@' + user.username + (isAdmin ? ' \u00b7 Admin' : '')) : (isAdmin ? 'Admin' : 'Viewer');

    anchor.setAttribute('aria-haspopup', 'menu');
    anchor.setAttribute('aria-expanded', 'false');
    anchor.setAttribute('aria-controls', 'user-menu');
    anchor.setAttribute('aria-label', 'User menu: ' + name);
    anchor.setAttribute('role', 'button');

    var menu = document.createElement('div');
    menu.id = 'user-menu';
    menu.className = 'user-menu hidden';
    menu.setAttribute('role', 'menu');

    var head = document.createElement('div');
    head.className = 'user-menu-head';
    var nEl = document.createElement('div');
    nEl.className = 'user-menu-name';
    nEl.textContent = name;
    var sEl = document.createElement('div');
    sEl.className = 'user-menu-sub';
    sEl.textContent = sub;
    head.appendChild(nEl);
    head.appendChild(sEl);
    menu.appendChild(head);

    function addLink(href, label, extraClass, iconSpec) {
      var a = document.createElement('a');
      a.className = 'user-menu-item' + (extraClass ? ' ' + extraClass : '');
      a.href = href;
      a.setAttribute('role', 'menuitem');
      a.appendChild(mkSvg(iconSpec));
      var sp = document.createElement('span');
      sp.textContent = label;
      a.appendChild(sp);
      menu.appendChild(a);
      return a;
    }

    addLink('/', 'Home', '', [['path', { d: 'M3 10.5L12 3l9 7.5' }], ['path', { d: 'M5 9.5V20h14V9.5' }]]);
    addLink('/user', 'User settings', '', [['circle', { cx: '12', cy: '8', r: '4' }], ['path', { d: 'M4 20c0-4 3.6-6 8-6s8 2 8 6' }]]);
    if (isAdmin) {
      addLink('/admin', 'Admin panel', 'user-menu-admin', [
        ['line', { x1: '4', y1: '21', x2: '4', y2: '14' }],
        ['line', { x1: '12', y1: '21', x2: '12', y2: '12' }],
        ['line', { x1: '20', y1: '21', x2: '20', y2: '16' }],
        ['line', { x1: '1', y1: '14', x2: '7', y2: '14' }],
        ['line', { x1: '9', y1: '8', x2: '15', y2: '8' }],
        ['line', { x1: '17', y1: '16', x2: '23', y2: '16' }]
      ]);
    }
    var div = document.createElement('div');
    div.className = 'user-menu-divider';
    div.setAttribute('role', 'separator');
    menu.appendChild(div);

    var out = document.createElement('button');
    out.type = 'button';
    out.className = 'user-menu-item user-menu-danger';
    out.setAttribute('role', 'menuitem');
    out.appendChild(mkSvg([
      ['path', { d: 'M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4' }],
      ['polyline', { points: '16 17 21 12 16 7' }],
      ['line', { x1: '21', y1: '12', x2: '9', y2: '12' }]
    ]));
    var outLabel = document.createElement('span');
    outLabel.textContent = 'Sign out';
    out.appendChild(outLabel);
    menu.appendChild(out);
    wrap.appendChild(menu);

    function close(restore) {
      if (menu.classList.contains('hidden')) return;
      menu.classList.add('hidden');
      anchor.setAttribute('aria-expanded', 'false');
      if (restore) anchor.focus();
    }
    function open() {
      menu.classList.remove('hidden');
      anchor.setAttribute('aria-expanded', 'true');
      var first = menu.querySelector('.user-menu-item');
      if (first) first.focus();
    }
    anchor.addEventListener('click', function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      if (menu.classList.contains('hidden')) open();
      else close(false);
    });
    document.addEventListener('click', function (ev) {
      if (!wrap.contains(ev.target)) close(false);
    });
    document.addEventListener('keydown', function (ev) {
      if (menu.classList.contains('hidden')) return;
      if (ev.key === 'Escape') { ev.preventDefault(); close(true); return; }
      if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
        var items = Array.prototype.slice.call(menu.querySelectorAll('.user-menu-item'));
        var visible = items.filter(function (n) { return n.offsetParent !== null; });
        if (!visible.length) return;
        ev.preventDefault();
        var idx = visible.indexOf(document.activeElement);
        var next = ev.key === 'ArrowDown'
          ? (idx + 1) % visible.length
          : (idx - 1 + visible.length) % visible.length;
        visible[next].focus();
      }
    });
    out.addEventListener('click', function () {
      close(false);
      if (typeof o.onLogout === 'function') { o.onLogout(); return; }
      fetch('/api/auth/logout', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-LiteJelly-Request': '1' }
      }).finally(function () { window.location.href = '/'; });
    });
    return { open: open, close: close, menu: menu };
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.shell = window.LiteJelly.shell || {};
  window.LiteJelly.shell.mountUserMenu = mountUserMenu;
})();
