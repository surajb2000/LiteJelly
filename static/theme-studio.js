/* Lazily loaded Theme Studio dialog builder (zero innerHTML). */
(function () {
  'use strict';

  var SURFACES = [
    { id: 'obsidian', name: 'Obsidian', sub: 'Default Studio' },
    { id: 'oled', name: 'OLED Black', sub: 'Pure #000' },
    { id: 'slate', name: 'Cinema Slate', sub: 'Cool Dusk' },
    { id: 'daylight', name: 'Daylight', sub: 'High Contrast' }
  ];
  var SEEDS = [
    { id: 'sky', label: 'Glacier Sky', hex: '#38bdf8' },
    { id: 'amber', label: 'Cinema Amber', hex: '#f59e0b' },
    { id: 'rose', label: 'Sakura Rose', hex: '#fb7185' },
    { id: 'emerald', label: 'Sage Mint', hex: '#34d399' },
    { id: 'violet', label: 'Twilight Violet', hex: '#a78bfa' },
    { id: 'cobalt', label: 'Cobalt', hex: '#60a5fa' }
  ];
  var SEED_LABELS = {
    sky: 'Glacier Sky',
    amber: 'Cinema Amber',
    rose: 'Sakura Rose',
    emerald: 'Sage Mint',
    violet: 'Twilight Violet',
    cobalt: 'Cobalt'
  };
  var SEED_HEX = {
    sky: '#38bdf8',
    amber: '#f59e0b',
    rose: '#fb7185',
    emerald: '#34d399',
    violet: '#a78bfa',
    cobalt: '#60a5fa'
  };

  var refs = null;
  var opts = null;

  function mk(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  function closeSvg() {
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    var p = document.createElementNS(ns, 'path');
    p.setAttribute('d', 'M18 6L6 18M6 6l12 12');
    p.setAttribute('stroke', 'currentColor');
    p.setAttribute('stroke-width', '2.2');
    p.setAttribute('stroke-linecap', 'round');
    svg.appendChild(p);
    return svg;
  }

  function build(modal) {
    while (modal.firstChild) modal.removeChild(modal.firstChild);
    var panel = mk('div', 'identify-panel theme-panel');

    var head = mk('div', 'identify-head');
    var headText = mk('div', 'identify-head-text');
    var title = mk('h2', '', 'Themes & Appearance');
    title.id = 'theme-modal-title';
    headText.appendChild(title);
    headText.appendChild(mk('p', 'identify-sub', 'Choose your surface palette and Material You accent seed'));
    var closeBtn = mk('button', 'icon-btn identify-close');
    closeBtn.id = 'theme-close';
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', 'Close theme dialog');
    closeBtn.appendChild(closeSvg());
    head.appendChild(headText);
    head.appendChild(closeBtn);
    panel.appendChild(head);

    var grid = mk('div', 'theme-studio-grid');
    var controls = mk('div', 'theme-studio-controls');

    var surfField = mk('div', 'identify-field');
    surfField.appendChild(mk('span', 'identify-label', 'Surface'));
    var surfGroup = mk('div', 'theme-surface-grid');
    surfGroup.id = 'theme-surface-group';
    surfGroup.setAttribute('role', 'radiogroup');
    surfGroup.setAttribute('aria-label', 'Surface style');
    SURFACES.forEach(function (s) {
      var btn = mk('button', 'surface-card');
      btn.type = 'button';
      btn.dataset.surface = s.id;
      btn.setAttribute('aria-checked', 'false');
      var mini = mk('span', 'surface-mini surface-mini-' + s.id);
      mini.setAttribute('aria-hidden', 'true');
      mini.appendChild(mk('span', 'surface-mini-bar'));
      mini.appendChild(mk('span', 'surface-mini-card'));
      btn.appendChild(mini);
      btn.appendChild(mk('span', 'surface-card-name', s.name));
      btn.appendChild(mk('span', 'surface-card-sub', s.sub));
      surfGroup.appendChild(btn);
    });
    surfField.appendChild(surfGroup);
    controls.appendChild(surfField);

    var seedField = mk('div', 'identify-field');
    seedField.appendChild(mk('span', 'identify-label', 'Material You Seed'));
    var seedGroup = mk('div', 'theme-swatches');
    seedGroup.id = 'theme-seed-group';
    seedGroup.setAttribute('role', 'radiogroup');
    seedGroup.setAttribute('aria-label', 'Accent color preset');
    SEEDS.forEach(function (s) {
      var sw = mk('button', 'theme-swatch');
      sw.type = 'button';
      sw.dataset.seed = s.id;
      sw.title = s.label;
      sw.setAttribute('aria-label', s.label);
      sw.style.background = s.hex;
      seedGroup.appendChild(sw);
    });
    var customWrap = mk('label', 'theme-custom-wrap');
    customWrap.title = 'Pick custom seed color';
    customWrap.appendChild(mk('span', 'sr-only', 'Custom accent color'));
    var customInput = document.createElement('input');
    customInput.id = 'theme-custom-color';
    customInput.type = 'color';
    customInput.value = '#38bdf8';
    customWrap.appendChild(customInput);
    seedGroup.appendChild(customWrap);
    var seedLabel = mk('span', 'theme-seed-label', 'Glacier Sky');
    seedLabel.id = 'theme-seed-label';
    seedGroup.appendChild(seedLabel);
    seedField.appendChild(seedGroup);
    controls.appendChild(seedField);
    grid.appendChild(controls);

    var previewCol = mk('div', 'theme-preview-col');
    previewCol.setAttribute('aria-hidden', 'true');
    var previewHead = mk('div', 'theme-preview-head');
    previewHead.appendChild(mk('span', 'identify-label', 'Live preview'));
    var savedNote = mk('span', 'theme-saved-note', 'Saved per user');
    savedNote.id = 'theme-saved-note';
    previewHead.appendChild(savedNote);
    previewCol.appendChild(previewHead);
    var stage = mk('div', 'theme-preview-stage');
    var nav = mk('div', 'theme-preview-nav');
    nav.appendChild(mk('span', 'theme-preview-dot'));
    nav.appendChild(mk('span', 'theme-preview-pill active', 'Home'));
    nav.appendChild(mk('span', 'theme-preview-pill', 'Shows'));
    nav.appendChild(mk('span', 'theme-preview-pill', 'Films'));
    stage.appendChild(nav);
    var card = mk('div', 'theme-preview-card');
    var thumb = mk('div', 'theme-preview-thumb');
    thumb.appendChild(mk('span', 'theme-preview-badge', 'MKV'));
    var prog = mk('span', 'theme-preview-progress');
    prog.appendChild(document.createElement('span'));
    thumb.appendChild(prog);
    card.appendChild(thumb);
    var meta = mk('div', 'theme-preview-meta');
    meta.appendChild(mk('span', 'theme-preview-title', 'Featured Showcase'));
    meta.appendChild(mk('span', 'theme-preview-sub', '4K HDR \u2022 68% watched'));
    meta.appendChild(mk('span', 'theme-preview-cta', '\u25b6 Resume'));
    card.appendChild(meta);
    stage.appendChild(card);
    previewCol.appendChild(stage);
    grid.appendChild(previewCol);
    panel.appendChild(grid);

    var actions = mk('div', 'identify-actions theme-actions');
    var resetBtn = mk('button', 'identify-btn identify-btn-secondary', 'Reset default');
    resetBtn.id = 'theme-reset';
    resetBtn.type = 'button';
    var doneBtn = mk('button', 'identify-btn identify-btn-primary', 'Done');
    doneBtn.id = 'theme-done';
    doneBtn.type = 'button';
    actions.appendChild(resetBtn);
    actions.appendChild(doneBtn);
    panel.appendChild(actions);

    modal.appendChild(panel);
    refs = {
      modal: modal,
      closeBtn: closeBtn,
      doneBtn: doneBtn,
      resetBtn: resetBtn,
      surfGroup: surfGroup,
      seedGroup: seedGroup,
      customInput: customInput,
      seedLabel: seedLabel,
      savedNote: savedNote
    };

    var colorTimer = null;
    function current() { return opts ? opts.getTheme() : { surface: 'obsidian', seed: 'sky', custom: '' }; }
    function apply(next, persist) { if (opts) opts.applyTheme(next, persist); }
    function close() { if (opts && opts.onClose) opts.onClose(); }

    closeBtn.addEventListener('click', close);
    doneBtn.addEventListener('click', close);
    modal.addEventListener('click', function (ev) { if (ev.target === modal) close(); });
    surfGroup.addEventListener('click', function (ev) {
      var btn = ev.target.closest('button[data-surface]');
      if (!btn) return;
      var cur = current();
      apply({ surface: btn.dataset.surface, seed: cur.seed, custom: cur.custom }, true);
    });
    seedGroup.addEventListener('click', function (ev) {
      var btn = ev.target.closest('button[data-seed]');
      if (!btn) return;
      var cur = current();
      apply({ surface: cur.surface, seed: btn.dataset.seed, custom: '' }, true);
    });
    customInput.addEventListener('input', function () {
      var cur = current();
      var next = { surface: cur.surface, seed: 'custom', custom: customInput.value };
      apply(next, 'local');
      if (colorTimer) clearTimeout(colorTimer);
      colorTimer = setTimeout(function () { colorTimer = null; apply(next, true); }, 300);
    });
    customInput.addEventListener('change', function () {
      if (colorTimer) { clearTimeout(colorTimer); colorTimer = null; }
      var cur = current();
      apply({ surface: cur.surface, seed: 'custom', custom: customInput.value }, true);
    });
    resetBtn.addEventListener('click', function () {
      apply({ surface: 'obsidian', seed: 'sky', custom: '' }, true);
    });
  }

  function sync(theme, who) {
    if (!refs || !theme) return;
    refs.surfGroup.querySelectorAll('button[data-surface]').forEach(function (btn) {
      var active = btn.dataset.surface === theme.surface;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-checked', active ? 'true' : 'false');
    });
    refs.seedGroup.querySelectorAll('button[data-seed]').forEach(function (btn) {
      btn.classList.toggle('active', btn.dataset.seed === theme.seed);
    });
    refs.customInput.value = theme.seed === 'custom' && theme.custom
      ? theme.custom
      : (SEED_HEX[theme.seed] || '#38bdf8');
    refs.seedLabel.textContent = theme.seed === 'custom' && theme.custom
      ? String(theme.custom).toUpperCase()
      : (SEED_LABELS[theme.seed] || 'Glacier Sky');
    refs.savedNote.textContent = who ? 'Saved for ' + who : 'Saved per user';
  }

  function open(modal, options) {
    opts = options || opts;
    if (!refs || refs.modal !== modal) build(modal);
    sync(opts.getTheme(), opts.getWho ? opts.getWho() : '');
    modal.classList.remove('hidden');
    if (refs.closeBtn) refs.closeBtn.focus();
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.themeStudio = { open: open, sync: sync };
})();
