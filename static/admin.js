/* LiteJelly admin page.
 *
 * No build step and no framework, same as the player. Kept to ES5-safe syntax
 * so it runs on the same engines: no optional chaining, no template literals
 * in hot paths, no replaceChildren.
 */
(function () {
  'use strict';

  var API = '/api/admin/settings';

  var state = {
    contentTypes: ['mixed'],
    presets: [],
    hwaccels: ['none'],
    restartFields: [],
    localIp: '',
    port: 0,
    userCount: 0,
    savedSnapshot: '',
    keyChecks: {}
  };

  function $(id) { return document.getElementById(id); }

  function clear(node) { window.LiteJelly.shell.clear(node); }

  function text(node, value) {
    clear(node);
    node.appendChild(document.createTextNode(value == null ? '' : String(value)));
  }

  function showStatus(statusId, message, kind) {
    var node = $(statusId);
    if (!node) { return; }
    node.className = 'save-status' + (kind ? ' ' + kind : '');
    text(node, message);
  }

  function showBanner(message, kind) {
    var banner = $('banner');
    if (!message) { banner.hidden = true; return; }
    banner.className = 'banner' + (kind ? ' ' + kind : '');
    text(banner, message);
    banner.hidden = false;
  }

  function gateError(id, message) {
    var node = $(id);
    if (!message) { node.hidden = true; return; }
    text(node, message);
    node.hidden = false;
  }

  function errorText(result, fallback) {
    var data = result && result.data ? result.data : {};
    if (data.errors && data.errors.length) { return data.errors.join(' '); }
    return data.error || fallback;
  }

  // Auth rides on an HttpOnly session cookie, so there is nothing to keep here.
  function request(method, url, body) {
    var headers = { 'X-LiteJelly-Admin': '1' };
    var options = { method: method, headers: headers, credentials: 'same-origin' };
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(body);
    }
    return fetch(url, options).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        return { ok: response.ok, status: response.status, data: data };
      });
    }, function () {
      return {
        ok: false,
        status: 0,
        networkError: true,
        data: { error: 'Could not reach the server.' }
      };
    });
  }

  // Disables a trigger while its async request runs and guarantees re-enable.
  function withBusy(buttonId, task) {
    var button = $(buttonId);
    if (button) { button.disabled = true; }
    function release() {
      if (button) { button.disabled = false; }
    }
    try {
      return Promise.resolve(task()).then(function (value) {
        release();
        return value;
      }, function (err) {
        release();
        throw err;
      });
    } catch (err) {
      release();
      return Promise.reject(err);
    }
  }

  // -- tabs ----------------------------------------------------------------

  function showPanel(panelId) {
    var tabs = $('tabs').querySelectorAll('.tab');
    for (var i = 0; i < tabs.length; i++) {
      var selected = tabs[i].getAttribute('data-panel') === panelId;
      tabs[i].setAttribute('aria-selected', selected ? 'true' : 'false');
      tabs[i].className = selected ? 'tab active' : 'tab';
      var panel = $(tabs[i].getAttribute('data-panel'));
      panel.hidden = !selected;
      if (selected) {
        panel.classList.remove('lj-panel-enter');
        void panel.offsetWidth;
        panel.classList.add('lj-panel-enter');
      }
    }
    try {
      window.localStorage.setItem('litejelly_admin_tab', panelId);
    } catch (e) { /* private mode */ }
    if (panelId === 'panel-logs') { loadLogs(); }
    if (panelId === 'panel-library') { loadSuggestions(); }
    if (panelId === 'panel-extensions') { loadExtensions(); }
    syncDirtyState();
    setAutoRefresh(panelId === 'panel-logs' && $('log-auto').checked);
    window.scrollTo(0, 0);
  }

  function initTabs() {
    var tabs = $('tabs').querySelectorAll('.tab');
    for (var i = 0; i < tabs.length; i++) {
      (function (index) {
        tabs[index].addEventListener('click', function () {
          showPanel(this.getAttribute('data-panel'));
        });
        tabs[index].addEventListener('keydown', function (event) {
          var next = null;
          if (event.key === 'ArrowRight') { next = (index + 1) % tabs.length; }
          else if (event.key === 'ArrowLeft') { next = (index - 1 + tabs.length) % tabs.length; }
          else if (event.key === 'Home') { next = 0; }
          else if (event.key === 'End') { next = tabs.length - 1; }
          if (next === null) { return; }
          event.preventDefault();
          tabs[next].focus();
          showPanel(tabs[next].getAttribute('data-panel'));
        });
      })(i);
    }
    var remembered = null;
    try {
      remembered = window.localStorage.getItem('litejelly_admin_tab');
    } catch (e) { /* private mode */ }
    showPanel(remembered && $(remembered) ? remembered : 'panel-general');
  }

  // -- provider keys & reachability ----------------------------------------

  // Only the provider's own answer may call a key or endpoint ready; typing proves nothing.
  var KEY_FIELDS = {
    tmdb: {
      label: 'TMDb',
      setting: 'tmdb_api_key',
      input: 'tmdb_api_key',
      drawer: 'tmdb-drawer',
      pill: 'tmdb-status',
      note: 'tmdb-check',
      button: 'tmdb-test',
      remove: 'tmdb-remove',
      cancel: 'tmdb-cancel'
    },
    omdb: {
      label: 'OMDb',
      setting: 'omdb_api_key',
      input: 'omdb_api_key',
      drawer: 'omdb-drawer',
      pill: 'omdb-status',
      note: 'omdb-check',
      button: 'omdb-test',
      remove: 'omdb-remove',
      cancel: 'omdb-cancel'
    }
  };
  var KEY_LOOKS = {
    empty: ['Needs key', 'needs-key'],
    unchecked: ['Not checked', 'unchecked'],
    checking: ['Checking\u2026', 'unchecked'],
    valid: ['Ready', 'ready'],
    rejected: ['Rejected', 'rejected'],
    failed: ['Couldn\u2019t check', 'needs-key']
  };
  var providerChecks = {};

  function setProviderPills(provider, look) {
    var pills = document.querySelectorAll('[data-provider-pill="' + provider + '"]');
    for (var i = 0; i < pills.length; i++) {
      pills[i].className = 'pill ' + look[1];
      text(pills[i], look[0]);
    }
  }

  function setProviderRowNotes(provider, msg, kind) {
    var notes = document.querySelectorAll('[data-provider-note="' + provider + '"]');
    for (var i = 0; i < notes.length; i++) {
      notes[i].hidden = !msg;
      notes[i].className = 'provider-note save-status' + (kind ? ' ' + kind : '');
      text(notes[i], msg || '');
    }
  }

  function setKeyButtonsLabel(provider, hasKey) {
    var btns = document.querySelectorAll('[data-key-toggle="' + provider + '"]');
    for (var i = 0; i < btns.length; i++) {
      text(btns[i], hasKey ? 'Edit key' : 'Add key');
    }
  }

  function toggleKeyDrawer(provider, triggerBtn, forceOpen) {
    var field = KEY_FIELDS[provider];
    var drawer = field && $(field.drawer);
    if (!drawer) { return; }
    var willOpen = typeof forceOpen === 'boolean' ? forceOpen : drawer.hidden;
    // Close any other open key drawer so only one stays expanded at a time.
    Object.keys(KEY_FIELDS).forEach(function (other) {
      if (other !== provider && $(KEY_FIELDS[other].drawer)) {
        $(KEY_FIELDS[other].drawer).hidden = true;
      }
    });
    if (!willOpen) {
      drawer.hidden = true;
      return;
    }
    if (triggerBtn && triggerBtn.closest) {
      var row = triggerBtn.closest('.provider');
      if (row && row.parentNode) {
        row.parentNode.insertBefore(drawer, row.nextSibling);
      }
    }
    drawer.hidden = false;
    var input = $(field.input);
    if (input) { input.focus(); }
  }

  function renderKey(provider) {
    var field = KEY_FIELDS[provider];
    var value = $(field.input).value.trim();
    var check = state.keyChecks[provider];
    var known = check && check.key === value;
    var current = !value ? 'empty' : (known ? check.state : 'unchecked');
    var look = KEY_LOOKS[current];
    setProviderPills(provider, look);
    setKeyButtonsLabel(provider, !!value);
    if ($(field.remove)) { $(field.remove).hidden = !value; }
    var kind = current === 'valid' ? 'ok'
      : (current === 'rejected' || current === 'failed') ? 'error' : '';
    var detail = current === 'valid' ? 'Accepted by ' + field.label + '.'
      : (known ? check.detail : '');
    showStatus(field.note, detail, kind);
    setProviderRowNotes(provider, current === 'valid' ? '' : detail, kind);
    text($(field.button), current === 'checking' ? 'Checking\u2026' : (value && known && check.saved ? 'Update key' : 'Add key'));
    $(field.button).disabled = !value || current === 'checking';
  }

  function syncProviderStatus() {
    Object.keys(KEY_FIELDS).forEach(renderKey);
  }

  function updateSavedSnapshotKey(settingKey, value) {
    if (!state.savedSnapshot) { return; }
    try {
      var snap = JSON.parse(state.savedSnapshot);
      snap[settingKey] = value;
      state.savedSnapshot = JSON.stringify(snap);
    } catch (e) {}
  }

  function checkKey(provider, force, options) {
    var field = KEY_FIELDS[provider];
    var value = $(field.input).value.trim();
    var saveOnValid = options && options.saveOnValid;
    var previous = state.keyChecks[provider];
    if (!value || (!force && previous && previous.key === value)) {
      renderKey(provider);
      return;
    }
    var pending = { key: value, state: 'checking', detail: '', saved: false };
    state.keyChecks[provider] = pending;
    renderKey(provider);
    var checkBtns = document.querySelectorAll('[data-check-provider="' + provider + '"]');
    for (var i = 0; i < checkBtns.length; i++) {
      checkBtns[i].disabled = true;
      checkBtns[i].classList.add('is-spinning');
    }
    function stopSpin() {
      for (var j = 0; j < checkBtns.length; j++) {
        checkBtns[j].disabled = false;
        checkBtns[j].classList.remove('is-spinning');
      }
    }
    function settle(outcome, detail, saved) {
      stopSpin();
      // A newer check for this provider owns the result.
      if (state.keyChecks[provider] !== pending) { return; }
      state.keyChecks[provider] = { key: value, state: outcome, detail: detail, saved: !!saved };
      renderKey(provider);
    }
    request('POST', '/api/admin/metadata/test', { provider: provider, key: value })
      .then(function (result) {
        if (result.networkError) {
          settle('failed', field.label + ' server is unreachable right now.', false);
          return;
        }
        var data = result.data || {};
        if (result.ok && data.state === 'valid') {
          if (saveOnValid) {
            var patch = {};
            patch[field.setting] = value;
            return request('POST', '/api/admin/settings', patch).then(function (savedRes) {
              if (savedRes.ok) {
                updateSavedSnapshotKey(field.setting, value);
                settle('valid', '', true);
                if ($(field.drawer)) { $(field.drawer).hidden = true; }
                setProviderRowNotes(provider, field.label + ' key verified and saved.', 'ok');
                syncDirtyState();
              } else {
                settle('failed', errorText(savedRes, 'Verified, but could not save key.'), false);
              }
            });
          }
          settle('valid', '', true);
        } else if (result.ok && KEY_LOOKS[data.state]) {
          settle(data.state, data.detail || '', false);
        } else {
          settle('failed', errorText(result, field.label + ' server could not be checked.'), false);
        }
      });
  }

  function removeProviderKey(provider) {
    var field = KEY_FIELDS[provider];
    var patch = {};
    patch[field.setting] = '';
    request('POST', '/api/admin/settings', patch).then(function (res) {
      if (!res.ok) {
        showStatus(field.note, errorText(res, 'Could not remove key.'), 'error');
        return;
      }
      $(field.input).value = '';
      updateSavedSnapshotKey(field.setting, '');
      delete state.keyChecks[provider];
      if ($(field.drawer)) { $(field.drawer).hidden = true; }
      renderKey(provider);
      setProviderRowNotes(provider, '', '');
      syncDirtyState();
    });
  }

  function checkProviderReachability(provider) {
    if (KEY_FIELDS[provider]) {
      checkKey(provider, true, { saveOnValid: false });
      return;
    }
    var token = (providerChecks[provider] || 0) + 1;
    providerChecks[provider] = token;
    var btns = document.querySelectorAll('[data-check-provider="' + provider + '"]');
    for (var i = 0; i < btns.length; i++) {
      btns[i].disabled = true;
      btns[i].classList.add('is-spinning');
    }
    setProviderPills(provider, ['Checking\u2026', 'unchecked']);
    setProviderRowNotes(provider, '', '');
    request('POST', '/api/admin/providers/check', { provider: provider }).then(function (result) {
      for (var j = 0; j < btns.length; j++) {
        btns[j].disabled = false;
        btns[j].classList.remove('is-spinning');
      }
      if (providerChecks[provider] !== token) { return; }
      var data = result.data || {};
      if (!result.networkError && result.ok && data.ok) {
        setProviderPills(provider, ['Ready', 'ready']);
        setProviderRowNotes(provider, data.detail || 'Reachable.', 'ok');
      } else {
        setProviderPills(provider, ['Unreachable', 'rejected']);
        var msg = result.networkError ? 'Could not reach server.' : (data.detail || errorText(result, 'Server unreachable.'));
        setProviderRowNotes(provider, msg, 'error');
      }
    });
  }

  function checkSavedKeys() {
    Object.keys(KEY_FIELDS).forEach(function (provider) { checkKey(provider, false); });
  }

  // -- media directory rows ------------------------------------------------

  // Capitalising the raw value gives "Qsv" and "Mediafoundation".
  var LABELS = {
    none: 'Software (libx264)',
    auto: 'Auto (measure and pick)',
    nvenc: 'NVIDIA NVENC',
    qsv: 'Intel Quick Sync',
    amf: 'AMD AMF',
    mediafoundation: 'Windows Media Foundation',
    videotoolbox: 'Apple VideoToolbox',
    mediacodec: 'Android MediaCodec'
  };

  function fillSelect(select, values, selected) {
    clear(select);
    for (var i = 0; i < values.length; i++) {
      var option = document.createElement('option');
      option.value = values[i];
      option.appendChild(document.createTextNode(LABELS[values[i]] ||
        values[i].charAt(0).toUpperCase() + values[i].slice(1)));
      if (values[i] === selected) { option.selected = true; }
      select.appendChild(option);
    }
  }

  function dirBasename(path) {
    var clean = String(path || '').replace(/[\\/]+$/, '');
    if (!clean) { return ''; }
    var parts = clean.split(/[\\/]/);
    return parts[parts.length - 1] || clean;
  }

  function updateDirSummary(row) {
    var path = (row.dataset.path || '').trim();
    var label = (row.dataset.label || '').trim();
    var typeVal = row.dataset.contentType || 'mixed';
    var typeLabel = LABELS[typeVal] || (typeVal.charAt(0).toUpperCase() + typeVal.slice(1));
    var unavailable = row.dataset.available === 'false' && !!path;
    text(row.querySelector('.dir-title'), label || dirBasename(path) || 'New directory');
    var pill = row.querySelector('.dir-pill');
    pill.setAttribute('data-type', typeVal);
    text(pill, unavailable ? (typeLabel + ' \u00b7 Unavailable') : typeLabel);
    var icon = row.querySelector('.dir-folder-icon');
    if (icon) { icon.setAttribute('data-type', typeVal); }
    text(row.querySelector('.dir-path-preview'), path || 'No path selected');
  }

  function addDirRow(entry) {
    entry = entry || { path: '', content_type: 'mixed', label: '' };
    var fragment = $('tpl-dir').content.cloneNode(true);
    var row = fragment.querySelector('.dir');
    row.dataset.path = entry.path || '';
    row.dataset.contentType = entry.content_type || 'mixed';
    row.dataset.label = entry.label || '';
    row.dataset.available = entry.available === false ? 'false' : 'true';
    updateDirSummary(row);

    function openRowModal() { openDirModal(row); }
    row.querySelector('.dir-summary-btn').addEventListener('click', openRowModal);
    row.querySelector('.dir-edit').addEventListener('click', openRowModal);
    $('dirs').appendChild(fragment);
    return row;
  }

  function readDirs() {
    var rows = $('dirs').querySelectorAll('.dir');
    var out = [];
    for (var i = 0; i < rows.length; i++) {
      var rawPath = (rows[i].dataset.path || '').replace(/[\r\n]+/g, '');
      if (!rawPath.trim()) { continue; }
      out.push({
        path: rawPath,
        content_type: rows[i].dataset.contentType || 'mixed',
        label: (rows[i].dataset.label || '').trim()
      });
    }
    return out;
  }

  // Shared hold-to-delete safety interaction (reused across Users, Folders & Extensions).
  var HOLD_DELETE_MS = 1500;
  function bindHoldDelete(btn, labelEl, idleLabel, onConfirm) {
    if (!btn) { return { cancel: function () {} }; }
    var timer = null;
    function cancel() {
      clearTimeout(timer);
      timer = null;
      btn.classList.remove('is-holding');
      if (labelEl) { text(labelEl, idleLabel); }
    }
    function start(ev) {
      if (ev && ev.type === 'keydown' && ev.key !== ' ' && ev.key !== 'Enter') { return; }
      if (ev && ev.type === 'keydown' && ev.repeat) { return; }
      if (btn.disabled || timer) { return; }
      if (ev) { ev.preventDefault(); }
      btn.classList.remove('is-holding');
      void btn.offsetWidth;
      btn.classList.add('is-holding');
      if (labelEl) { text(labelEl, 'Keep holding\u2026'); }
      timer = setTimeout(function () {
        cancel();
        onConfirm();
      }, HOLD_DELETE_MS);
    }
    btn.addEventListener('pointerdown', start);
    btn.addEventListener('pointerup', cancel);
    btn.addEventListener('pointerleave', cancel);
    btn.addEventListener('pointercancel', cancel);
    btn.addEventListener('keydown', start);
    btn.addEventListener('keyup', cancel);
    btn.addEventListener('blur', cancel);
    return { cancel: cancel };
  }

  function makeEditSvg() {
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('width', '15');
    svg.setAttribute('height', '15');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.8');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    var p1 = document.createElementNS(ns, 'path');
    p1.setAttribute('d', 'M12 20h9');
    var p2 = document.createElementNS(ns, 'path');
    p2.setAttribute('d', 'M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z');
    svg.appendChild(p1);
    svg.appendChild(p2);
    return svg;
  }

  function syncSidebarNodeInfo() {
    if ($('admin-node-title') && $('server_name') && $('server_name').value.trim()) {
      text($('admin-node-title'), $('server_name').value.trim());
    }
    if ($('admin-node-sub')) {
      text($('admin-node-sub'), state.userCount + (state.userCount === 1 ? ' active viewer' : ' active viewers'));
    }
    var modeEl = $('admin-node-mode');
    if (modeEl) {
      var h = ($('host') && $('host').value.trim() || '').toLowerCase();
      var isLocal = h === '127.0.0.1' || h === 'localhost' || h === '::1';
      modeEl.hidden = !isLocal;
    }
  }

  function syncConfigJsonPreview() {
    var pre = $('cfg-json-preview');
    if (!pre) { return; }
    var hostVal = ($('host') && $('host').value.trim()) || '0.0.0.0';
    var portRaw = $('port') && $('port').value.trim();
    var portVal = portRaw ? Number(portRaw) : 8000;
    var obj = { host: hostVal, port: isNaN(portVal) ? 8000 : portVal };
    var splitList = function (id) {
      var node = $(id);
      if (!node) { return []; }
      return node.value.split(',').map(function (s) { return s.trim(); }).filter(Boolean);
    };
    var hosts = splitList('cfg-gen-hosts');
    var proxies = splitList('cfg-gen-proxies');
    var cert = ($('cfg-gen-cert') && $('cfg-gen-cert').value.trim()) || '';
    var key = ($('cfg-gen-key') && $('cfg-gen-key').value.trim()) || '';
    if (hosts.length) { obj.trusted_hosts = hosts; }
    if (proxies.length) { obj.trusted_proxies = proxies; }
    if (cert) { obj.tls_cert = cert; }
    if (key) { obj.tls_key = key; }
    pre.textContent = JSON.stringify(obj, null, 2);
  }

  function openSimpleModal(id, focusId) {
    var modal = $(id);
    if (!modal) { return; }
    modal.hidden = false;
    var f = focusId && $(focusId);
    if (f) { f.focus(); }
  }

  function closeSimpleModal(id) {
    var modal = $(id);
    if (modal) { modal.hidden = true; }
  }

  function wireSimpleModal(modalId, openId, closeId, focusId) {
    var modal = $(modalId);
    if (!modal) { return; }
    if ($(openId)) {
      $(openId).addEventListener('click', function () { openSimpleModal(modalId, focusId); });
    }
    if ($(closeId)) {
      $(closeId).addEventListener('click', function () { closeSimpleModal(modalId); });
    }
    modal.addEventListener('click', function (ev) {
      if (ev.target === modal) { closeSimpleModal(modalId); }
    });
  }

  function setAllDbSecretChecks(checked) {
    for (var i = 0; i < DB_SECRET_CHECKS.length; i++) {
      var box = $(DB_SECRET_CHECKS[i][0]);
      if (box) { box.checked = !!checked; }
    }
    syncDbExportLabel();
  }

  var SIMPLE_MODALS = ['net-modal', 'acct-modal', 'db-backup-modal', 'os-modal', 'ext-repo-modal', 'ext-feed-modal'];

  function closeAnySimpleModal() {
    for (var i = 0; i < SIMPLE_MODALS.length; i++) {
      var el = $(SIMPLE_MODALS[i]);
      if (el && !el.hidden) { el.hidden = true; return true; }
    }
    return false;
  }

  function setSidebarCollapsed(collapsed) {
    var layout = $('settings-layout');
    var btn = $('sidebar-collapse');
    if (!layout || !btn) { return; }
    layout.classList.toggle('is-sidebar-collapsed', !!collapsed);
    btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    btn.setAttribute('aria-label', collapsed ? 'Expand sidebar' : 'Collapse sidebar');
    btn.setAttribute('title', collapsed ? 'Expand sidebar' : 'Collapse sidebar');
    try { window.localStorage.setItem('litejelly_admin_sidebar_collapsed', collapsed ? '1' : '0'); } catch (_e) {}
  }

  var dirModalState = { row: null, opener: null, holdCtrl: null };

  function cancelDirHoldDelete() {
    if (dirModalState.holdCtrl) { dirModalState.holdCtrl.cancel(); }
  }

  function openDirModal(row) {
    cancelDirHoldDelete();
    dirModalState.row = row || null;
    dirModalState.opener = document.activeElement;
    var isEdit = !!row;
    text($('dir-modal-title'), isEdit ? 'Edit folder' : 'Add folder');
    text($('dir-modal-save'), isEdit ? 'Save folder' : 'Add folder');
    $('dir-modal-delete').hidden = !isEdit;
    var err = $('dir-modal-error');
    if (err) { err.hidden = true; err.textContent = ''; }
    fillSelect($('dir-modal-type'), state.contentTypes, isEdit ? (row.dataset.contentType || 'mixed') : 'mixed');
    $('dir-modal-path').value = isEdit ? (row.dataset.path || '') : '';
    $('dir-modal-label').value = isEdit ? (row.dataset.label || '') : '';
    $('dir-modal').hidden = false;
    $('dir-modal-path').focus();
  }

  function closeDirModal() {
    cancelDirHoldDelete();
    $('dir-modal').hidden = true;
    var opener = dirModalState.opener;
    dirModalState.row = null;
    dirModalState.opener = null;
    if (opener && opener.focus && document.body.contains(opener)) { opener.focus(); }
  }

  function saveDirModal() {
    var pathVal = ($('dir-modal-path').value || '').replace(/[\r\n]+/g, '').trim();
    if (!pathVal) {
      var err = $('dir-modal-error');
      err.textContent = 'Choose or enter a folder path.';
      err.hidden = false;
      $('dir-modal-path').focus();
      return;
    }
    var typeVal = $('dir-modal-type').value || 'mixed';
    var labelVal = ($('dir-modal-label').value || '').trim();
    if (dirModalState.row) {
      dirModalState.row.dataset.path = pathVal;
      dirModalState.row.dataset.contentType = typeVal;
      dirModalState.row.dataset.label = labelVal;
      updateDirSummary(dirModalState.row);
    } else {
      addDirRow({ path: pathVal, content_type: typeVal, label: labelVal });
    }
    syncDirtyState();
    closeDirModal();
  }

  // -- form <-> settings ---------------------------------------------------

  var STRING_FIELDS = [
    ['server_name', ''],
    ['host', ''],
    ['tmdb_api_key', ''],
    ['omdb_api_key', ''],
    ['anilist_client_id', ''],
    ['anilist_client_secret', ''],
    ['mal_client_id', ''],
    ['trakt_client_id', ''],
    ['trakt_client_secret', ''],
    ['ffmpeg_path', ''],
    ['ffprobe_path', ''],
    ['log_verbosity', 'info']
  ];

  var BOOL_FIELDS = [
    ['hls_enabled', true],
    ['mdns_enabled', true],
    ['allow_hevc_direct', false],
    ['auto_deinterlace', false],
    ['trickplay', true],
    ['online_metadata', false],
    ['allow_viewer_identify', true],
    ['extensions_enabled', true],
    ['extensions_allow_nsfw', false],
    ['auto_scan', true],
    ['log_to_file', true],
    ['log_to_console', false]
  ];

  var NUMERIC_FIELDS = [
    'port', 'scan_interval', 'thumbnail_workers', 'trickplay_interval',
    'stream_buffer_mb', 'max_cache_mb', 'image_max_cache_mb', 'hls_max_cache_mb',
    'log_max_mb', 'log_backups', 'tracker_scrobble_percent'
  ];

  function number(id) {
    var value = $(id).value.trim();
    return value === '' ? null : Number(value);
  }

  function isDirty() {
    return !!state.savedSnapshot && JSON.stringify(collect()) !== state.savedSnapshot;
  }

  function syncDirtyState() {
    var bar = $('save-bar');
    var hint = $('save-hint');
    if (!bar || !hint) { return; }
    var dirty = isDirty();
    bar.classList.toggle('is-dirty', dirty);
    var onExt = $('panel-extensions') && !$('panel-extensions').hidden;
    bar.hidden = onExt && !dirty;
    text(hint, dirty ? 'Unsaved changes — press Save settings to apply' : 'All changes saved');
  }

  function fillForm(settings) {
    var i;
    for (i = 0; i < STRING_FIELDS.length; i++) {
      var strSpec = STRING_FIELDS[i];
      $(strSpec[0]).value = settings[strSpec[0]] || strSpec[1];
    }
    for (i = 0; i < BOOL_FIELDS.length; i++) {
      var boolSpec = BOOL_FIELDS[i];
      $(boolSpec[0]).checked = boolSpec[1]
        ? settings[boolSpec[0]] !== false
        : settings[boolSpec[0]] === true;
    }
    for (i = 0; i < NUMERIC_FIELDS.length; i++) {
      var key = NUMERIC_FIELDS[i];
      $(key).value = settings[key] == null ? '' : settings[key];
    }

    syncProviderStatus();
    checkSavedKeys();

    var tc = settings.transcode || {};
    fillSelect($('tc_preset'), state.presets, tc.preset);
    fillSelect($('tc_hwaccel'), state.hwaccels, tc.hwaccel || 'none');
    $('tc_video_codec').value = tc.video_codec || 'libx264';
    $('tc_audio_codec').value = tc.audio_codec || 'aac';
    $('tc_crf').value = tc.crf == null ? '' : tc.crf;
    $('tc_max_concurrent').value = tc.max_concurrent == null ? '' : tc.max_concurrent;
    $('tc_max_video_bitrate').value = tc.max_video_bitrate || '';
    $('tc_audio_bitrate').value = tc.audio_bitrate || '';
    setResolution(tc.resolution);

    clear($('dirs'));
    var dirs = settings.media_dirs || [];
    state.mediaDirs = dirs;
    for (i = 0; i < dirs.length; i++) { addDirRow(dirs[i]); }
    renderUserRootChoices(dirs);

    state.port = settings.port || state.port;
    $('setup').hidden = dirs.length > 0;
    syncProfilesCard();
    state.savedSnapshot = JSON.stringify(collect());
    syncDirtyState();
  }

  // The select only lists common rungs; keep a custom value from config.json.
  function setResolution(value) {
    var select = $('tc_resolution');
    if (!value) { return; }
    for (var i = 0; i < select.options.length; i++) {
      if (select.options[i].value === value) {
        select.value = value;
        return;
      }
    }
    var option = document.createElement('option');
    option.value = value;
    option.appendChild(document.createTextNode(value + ' (custom)'));
    select.appendChild(option);
    select.value = value;
  }

  function collect() {
    var i;
    var payload = {
      media_dirs: readDirs(),
      transcode: {
        video_codec: $('tc_video_codec').value.trim(),
        audio_codec: $('tc_audio_codec').value.trim(),
        preset: $('tc_preset').value,
        hwaccel: $('tc_hwaccel').value,
        resolution: $('tc_resolution').value.trim(),
        max_video_bitrate: $('tc_max_video_bitrate').value.trim(),
        audio_bitrate: $('tc_audio_bitrate').value.trim()
      }
    };

    for (i = 0; i < STRING_FIELDS.length; i++) {
      var name = STRING_FIELDS[i][0];
      payload[name] = $(name).value.trim();
    }
    for (i = 0; i < BOOL_FIELDS.length; i++) {
      var flag = BOOL_FIELDS[i][0];
      payload[flag] = $(flag).checked;
    }
    for (i = 0; i < NUMERIC_FIELDS.length; i++) {
      var numKey = NUMERIC_FIELDS[i];
      var value = number(numKey);
      if (value !== null) { payload[numKey] = value; }
    }

    var crf = number('tc_crf');
    if (crf !== null) { payload.transcode.crf = crf; }
    var concurrent = number('tc_max_concurrent');
    if (concurrent !== null) { payload.transcode.max_concurrent = concurrent; }

    return payload;
  }

  function fillStatus(data) {
    text($('stat-version'), data.version || '—');
    var mdns = data.mdns || {};
    var mdnsSeen = '';
    if (mdns.active) {
      // Shows whether lookups reach this machine at all, the first thing to check when .local fails.
      mdnsSeen = mdns.last_query_age == null
        ? ' · no lookups received yet'
        : ' · ' + mdns.queries + ' lookups, last ' + mdns.last_query_age + 's ago from ' + mdns.last_query_from;
    }
    text($('stat-mdns'), mdns.active
      ? (mdns.url + mdnsSeen)
      : (mdns.enabled ? ('Unavailable' + (mdns.error ? ' — ' + mdns.error : '')) : 'Disabled'));
    var library = data.library || {};
    text($('stat-videos'), library.count == null ? '—' :
         library.count + (library.scanning ? ' (scanning…)' : ''));
    var ffmpeg = data.ffmpeg || {};
    text($('stat-ffmpeg'), ffmpeg.available ? ffmpeg.ffmpeg_path : 'Not found');
    text($('stat-ffprobe'), ffmpeg.can_probe ? ffmpeg.ffprobe_path : 'Not found');
    text($('stat-settings'), data.settings_file || '—');
    if (!ffmpeg.available) {
      showBanner('ffmpeg was not found. Only browser-native files will play, ' +
                 'and thumbnails and embedded subtitles are unavailable.', 'warn');
    }
    fillMetadata(data.metadata || {});
    fillHlsUsage(data.hls || {});
    fillImageUsage(data.images || {});
    loadPlaybackDiag();
  }

  function fillImageUsage(info) {
    var available = !!(info && info.available);
    var version = info && info.version ? 'Pillow ' + info.version : 'Pillow';
    var fmtLabel = info && info.webp ? 'WebP active' : 'JPEG active';
    text($('stat-images'), available ? (version + ' (' + fmtLabel + ')') : 'Not installed (original files)');
    var bytes = info && typeof info.bytes === 'number' ? info.bytes : 0;
    var files = info && typeof info.files === 'number' ? info.files : 0;
    var mb = (bytes / (1024 * 1024)).toFixed(1);
    text($('image-cache-usage'),
      available
        ? 'Using ' + mb + ' MB across ' + files + ' resized image' + (files === 1 ? '' : 's')
        : 'Pillow not installed — install pillow (pip install pillow) to enable WebP resizing.');
  }

  function clearImageCache() {
    showStatus('image-cache-status', 'Clearing…');
    withBusy('image-cache-clear', function () {
      return request('POST', '/api/admin/images/clear', {}).then(function (result) {
        if (!result.ok) {
          showStatus('image-cache-status', errorText(result, 'Clear failed'), 'error');
          return;
        }
        var freedMb = ((result.data.removed_bytes || 0) / (1024 * 1024)).toFixed(1);
        fillImageUsage(result.data.images || {});
        showStatus('image-cache-status', 'Freed ' + freedMb + ' MB', 'ok');
      });
    });
  }

  function fillHlsUsage(info) {
    var bytes = info && typeof info.bytes === 'number' ? info.bytes : 0;
    var sessions = info && typeof info.sessions === 'number' ? info.sessions : 0;
    var active = info && typeof info.active === 'number' ? info.active : 0;
    var mb = (bytes / (1024 * 1024)).toFixed(1);
    text($('hls-cache-usage'),
      'Using ' + mb + ' MB across ' + sessions + ' cached stream' + (sessions === 1 ? '' : 's') +
      (active ? ' (' + active + ' active)' : ''));
  }

  function clearHlsCache() {
    showStatus('hls-status', 'Clearing…');
    withBusy('hls-clear', function () {
      return request('POST', '/api/admin/hls/clear', {}).then(function (result) {
        if (!result.ok) {
          showStatus('hls-status', errorText(result, 'Clear failed'), 'error');
          return;
        }
        var freedMb = ((result.data.removed_bytes || 0) / (1024 * 1024)).toFixed(1);
        fillHlsUsage(result.data.hls || {});
        showStatus('hls-status', 'Freed ' + freedMb + ' MB', 'ok');
      });
    });
  }

  function renderPlaybackDiag(events) {
    var box = $('diag-list');
    if (!box) { return; }
    box.replaceChildren();
    if (!Array.isArray(events) || !events.length) {
      box.textContent = 'No fallbacks recorded.';
      return;
    }
    var list = document.createElement('ul');
    list.style.margin = '0';
    list.style.paddingLeft = '18px';
    events.slice(0, 20).forEach(function (ev) {
      var li = document.createElement('li');
      var ts = ev.at ? new Date(ev.at * 1000).toLocaleTimeString() : '--:--:--';
      var parts = [ts, (ev.from_mode || '?') + ' → ' + (ev.to_mode || '?')];
      if (ev.ext_id) { parts.push(ev.ext_id + (ev.server ? ' (' + ev.server + ')' : '')); }
      if (ev.event) { parts.push(ev.event); }
      if (ev.codec) { parts.push(ev.codec); }
      if (ev.resume_sec) { parts.push('@ ' + ev.resume_sec + 's'); }
      if (ev.reason) { parts.push(ev.reason); }
      li.textContent = parts.join(' · ');
      list.appendChild(li);
    });
    box.appendChild(list);
  }

  function loadPlaybackDiag() {
    if (!$('diag-list')) { return Promise.resolve(); }
    return request('GET', '/api/admin/playback/diag').then(function (result) {
      if (!result.ok) { return; }
      renderPlaybackDiag(result.data.events || []);
    });
  }

  function clearPlaybackDiag() {
    showStatus('diag-status', 'Clearing…');
    withBusy('diag-clear', function () {
      return request('POST', '/api/admin/playback/diag/clear', {}).then(function (result) {
        if (!result.ok) {
          showStatus('diag-status', errorText(result, 'Clear failed'), 'error');
          return;
        }
        renderPlaybackDiag([]);
        showStatus('diag-status', 'Cleared', 'ok');
      });
    });
  }

  var identify = {
    folders: [],
    items: []
  };

  function syncIdentifyFields() {
    var scope = $('id-scope').value;
    var kind = $('id-kind').value;
    $('id-ep-fields').hidden = scope !== 'file' || kind === 'movies';
  }

  function fillIdentifyTargets() {
    var scope = $('id-scope').value;
    var select = $('id-target');
    var list = scope === 'folder' ? identify.folders : identify.items;
    clear(select);
    for (var i = 0; i < list.length; i++) {
      var entry = list[i];
      var option = document.createElement('option');
      if (scope === 'folder') {
        option.value = entry.dir_index + '\n' + entry.folder;
        option.appendChild(document.createTextNode(
          entry.folder + ' (' + entry.count + ' files · ' + entry.category + ')'
        ));
      } else {
        option.value = entry.id;
        option.appendChild(document.createTextNode(
          (entry.folder ? entry.folder + '/' : '') + entry.filename +
          ' [' + entry.category + ']'
        ));
      }
      select.appendChild(option);
    }
    $('id-save').disabled = !list.length;
    applyIdentifyDefaults();
  }

  function applyIdentifyDefaults() {
    var scope = $('id-scope').value;
    var val = $('id-target').value;
    var chosen = null;
    if (scope === 'folder') {
      for (var i = 0; i < identify.folders.length; i++) {
        var f = identify.folders[i];
        if ((f.dir_index + '\n' + f.folder) === val) { chosen = f; break; }
      }
      if (chosen) {
        $('id-kind').value = chosen.category || 'shows';
        $('id-title').value = chosen.title || '';
      }
    } else {
      for (var j = 0; j < identify.items.length; j++) {
        if (identify.items[j].id === val) { chosen = identify.items[j]; break; }
      }
      if (chosen) {
        $('id-kind').value = chosen.category || 'movies';
        $('id-title').value = chosen.title || '';
        $('id-season').value = chosen.season != null ? String(chosen.season) : '';
        $('id-episode').value = chosen.episode != null ? String(chosen.episode) : '';
        $('id-ep-title').value = chosen.episode_title || '';
      }
    }
    syncIdentifyFields();
  }

  function loadIdentifyItems() {
    return request('GET', '/api/admin/library/items').then(function (result) {
      if (!result.ok || !result.data) { return; }
      identify.folders = result.data.folders || [];
      identify.items = result.data.items || [];
      if (!identify.folders.length && identify.items.length) {
        $('id-scope').value = 'file';
      }
      fillIdentifyTargets();
    });
  }

  function saveIdentify() {
    var scope = $('id-scope').value;
    var targetVal = $('id-target').value;
    var title = $('id-title').value.trim();
    if (!targetVal || !title) {
      showStatus('id-status', 'Choose a target and enter a title.', 'error');
      return;
    }
    var payload = {
      scope: scope,
      kind: $('id-kind').value,
      title: title
    };
    if (scope === 'folder') {
      var idx = targetVal.indexOf('\n');
      payload.dir_index = Number(targetVal.slice(0, idx));
      payload.folder = targetVal.slice(idx + 1);
    } else {
      payload.video_id = targetVal;
      if (payload.kind !== 'movies') {
        if ($('id-season').value !== '') { payload.season = Number($('id-season').value); }
        if ($('id-episode').value !== '') { payload.episode = Number($('id-episode').value); }
        if ($('id-ep-title').value.trim()) { payload.episode_title = $('id-ep-title').value.trim(); }
      }
    }
    showStatus('id-status', 'Saving & scanning…');
    withBusy('id-save', function () {
      return request('POST', '/api/admin/library/identify', payload).then(function (result) {
        if (!result.ok) {
          showStatus('id-status', errorText(result, 'Save failed'), 'error');
          return;
        }
        showStatus('id-status', 'Saved ' + result.data.nfo + ' and rescanned', 'ok');
        load();
      });
    });
  }

  // -- suggested metadata edits queue ------------------------------------

  function setSuggestionsBadge(count) {
    var badge = $('tab-library-count');
    if (!badge) { return; }
    var n = Number(count) || 0;
    badge.hidden = n <= 0;
    text(badge, String(n));
  }

  function formatSuggestionMeta(item) {
    var parts = [];
    if (item.current_title) {
      parts.push(item.current_title + (item.current_kind ? ' (' + item.current_kind + ')' : ''));
    }
    var target = (item.suggested_title || '') + (item.suggested_kind ? ' (' + item.suggested_kind + (item.suggested_year ? ', ' + item.suggested_year : '') + ')' : '');
    return (parts.length ? parts.join('') + ' \u2192 ' : '') + target;
  }

  function resolveSuggestion(id, action) {
    showStatus('suggestions-status', action === 'approve' ? 'Applying match\u2026' : 'Rejecting\u2026');
    request('POST', '/api/admin/suggestions/resolve', { id: id, action: action }).then(function (result) {
      if (!result.ok) {
        showStatus('suggestions-status', errorText(result, 'Action failed'), 'error');
        return;
      }
      showStatus('suggestions-status', action === 'approve' ? 'Approved and rescanned.' : 'Suggestion rejected.', 'ok');
      setSuggestionsBadge(result.data.pending_count);
      loadSuggestions();
      if (action === 'approve') { load(); }
    });
  }

  function renderSuggestions(items, pendingCount) {
    var list = $('suggestions-list');
    if (!list) { return; }
    clear(list);
    setSuggestionsBadge(pendingCount);
    if (!items || !items.length) {
      var empty = document.createElement('p');
      empty.className = 'hint';
      empty.appendChild(document.createTextNode('No pending edits from viewers.'));
      list.appendChild(empty);
      return;
    }
    for (var i = 0; i < items.length; i++) {
      (function (item) {
        var row = document.createElement('div');
        row.className = 'user-row';
        var info = document.createElement('div');
        info.className = 'user-meta';
        var title = document.createElement('strong');
        title.appendChild(document.createTextNode(formatSuggestionMeta(item)));
        var sub = document.createElement('span');
        sub.className = 'hint';
        var by = item.submitted_by || 'Viewer';
        var where = item.scope === 'folder' && item.folder ? ('Folder: ' + item.folder) : 'Single file';
        sub.appendChild(document.createTextNode('By ' + by + ' \u00b7 ' + where));
        info.appendChild(title);
        info.appendChild(sub);

        var actions = document.createElement('div');
        actions.className = 'user-actions';
        var approve = document.createElement('button');
        approve.type = 'button';
        approve.className = 'btn';
        approve.appendChild(document.createTextNode('Approve'));
        approve.addEventListener('click', function () { resolveSuggestion(item.id, 'approve'); });
        var reject = document.createElement('button');
        reject.type = 'button';
        reject.className = 'btn danger';
        reject.appendChild(document.createTextNode('Reject'));
        reject.addEventListener('click', function () { resolveSuggestion(item.id, 'reject'); });
        actions.appendChild(approve);
        actions.appendChild(reject);

        row.appendChild(info);
        row.appendChild(actions);
        list.appendChild(row);
      })(items[i]);
    }
  }

  function loadSuggestions() {
    if (!$('suggestions-list')) { return; }
    request('GET', '/api/admin/suggestions?status=pending').then(function (result) {
      if (!result.ok) { return; }
      renderSuggestions(result.data.suggestions || [], result.data.pending_count || 0);
    });
  }

  // -- metadata cache ------------------------------------------------------

  function fillMetadata(meta) {
    text($('meta-count'), meta.enabled ? (meta.records || 0) : 'Online metadata is off');
    var select = $('meta-show');
    var chosen = select.value;
    clear(select);
    var shows = meta.shows || [];
    for (var i = 0; i < shows.length; i++) {
      var option = document.createElement('option');
      option.value = shows[i].series_id;
      option.appendChild(document.createTextNode(shows[i].title));
      select.appendChild(option);
    }
    if (chosen) { select.value = chosen; }
    var idle = !meta.enabled || !shows.length;
    $('meta-forget').disabled = idle;
    $('meta-clear').disabled = !meta.enabled;
  }

  function forgetShow() {
    var seriesId = $('meta-show').value;
    if (!seriesId) { return; }
    showStatus('meta-status', 'Clearing…');
    withBusy('meta-forget', function () {
      return request('POST', '/api/admin/metadata/forget', { series_id: seriesId })
        .then(function (result) {
          if (!result.ok) {
            showStatus('meta-status', errorText(result, 'Failed'), 'error');
            return;
          }
          showStatus('meta-status', 'Cleared ' + result.data.title + ', rescanning', 'ok');
          window.setTimeout(load, 1500);
        });
    });
  }

  function clearMetadata() {
    if (!window.confirm('Forget every cached lookup? They will be fetched again.')) {
      return;
    }
    showStatus('meta-status', 'Clearing…');
    withBusy('meta-clear', function () {
      return request('POST', '/api/admin/metadata/clear', {}).then(function (result) {
        if (!result.ok) {
          showStatus('meta-status', errorText(result, 'Failed'), 'error');
          return;
        }
        showStatus('meta-status', 'Removed ' + result.data.removed + ' records', 'ok');
        window.setTimeout(load, 1500);
      });
    });
  }

  // -- OpenSubtitles -------------------------------------------------------

  function openSubtitlesState(info) {
    if (!info || !(info.has_key || info.username || info.has_password)) {
      return 'Not set up';
    }
    if (!info.configured) { return 'Incomplete: needs a key, a username and a password'; }
    if (info.verified) { return 'Ready, signed in as ' + info.username; }
    if (info.error) { return 'Sign-in failed: ' + info.error; }
    return 'Saved, not checked yet';
  }

  function renderOpenSubtitles(info) {
    text($('os-state'), openSubtitlesState(info));
    if (info && info.username) { $('os_username').value = info.username; }
    // The key and the password are never sent back, so the boxes stay empty
    // and blank means "keep what is stored".
    $('os_api_key').value = '';
    $('os_password').value = '';
  }

  function loadOpenSubtitles() {
    request('GET', '/api/admin/opensubtitles').then(function (result) {
      if (result.ok && result.data) { renderOpenSubtitles(result.data.opensubtitles); }
    });
  }

  function saveOpenSubtitles() {
    showStatus('os-status', 'Saving…');
    withBusy('os-save', function () {
      return request('POST', '/api/admin/opensubtitles', {
        api_key: $('os_api_key').value,
        username: $('os_username').value,
        password: $('os_password').value
      }).then(function (result) {
        if (!result.ok) {
          showStatus('os-status', errorText(result, 'Failed'), 'error');
          return;
        }
        renderOpenSubtitles(result.data.opensubtitles);
        showStatus('os-status', 'Saved', 'ok');
        if (result.data.opensubtitles && result.data.opensubtitles.configured) {
          testOpenSubtitles();
        }
      });
    });
  }

  function testOpenSubtitles() {
    showStatus('os-status', 'Signing in\u2026');
    withBusy('os-test', function () {
      return request('POST', '/api/admin/opensubtitles/test', {}).then(function (result) {
        if (!result.ok) {
          var message = errorText(result, 'Failed');
          text($('os-state'), 'Sign-in failed: ' + message);
          showStatus('os-status', message, 'error');
          return;
        }
        text($('os-state'), 'Ready, signed in as ' + result.data.username);
        showStatus('os-status', 'Signed in as ' + result.data.username, 'ok');
      });
    });
  }

  function forgetOpenSubtitles() {
    if (!window.confirm('Forget the OpenSubtitles key and account?')) { return; }
    showStatus('os-status', 'Clearing…');
    withBusy('os-forget', function () {
      return request('POST', '/api/admin/opensubtitles', { forget: true })
        .then(function (result) {
          if (!result.ok) {
            showStatus('os-status', errorText(result, 'Failed'), 'error');
            return;
          }
          $('os_username').value = '';
          renderOpenSubtitles(result.data.opensubtitles);
          showStatus('os-status', 'Cleared', 'ok');
        });
    });
  }

  // -- profiles ------------------------------------------------------------

  function renderProfiles(list) {
    var host = $('profiles');
    clear(host);
    for (var i = 0; i < list.length; i++) {
      host.appendChild(profileRow(list[i], list.length > 1));
    }
  }

  function profileRow(profile, deletable) {
    var row = document.createElement('li');
    row.className = 'profile-row';
    var input = document.createElement('input');
    input.type = 'text';
    input.maxLength = 24;
    input.value = profile.name;
    input.setAttribute('aria-label', 'Name of profile ' + profile.name);
    // Enter would otherwise submit the settings form this card sits in.
    input.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        renameProfile(profile, input.value);
      }
    });
    var rename = document.createElement('button');
    rename.type = 'button';
    rename.className = 'btn';
    rename.textContent = 'Rename';
    rename.addEventListener('click', function () { renameProfile(profile, input.value); });
    var remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'btn danger';
    remove.textContent = 'Delete';
    remove.disabled = !deletable;
    if (!deletable) { remove.title = 'The last profile cannot be deleted'; }
    remove.addEventListener('click', function () { deleteProfile(profile); });
    row.appendChild(input);
    row.appendChild(rename);
    row.appendChild(remove);
    return row;
  }

  function profileResult(result, done) {
    if (!result.ok) {
      showStatus('profile-status', errorText(result, 'Failed'), 'error');
      return false;
    }
    renderProfiles(result.data.profiles || []);
    showStatus('profile-status', done, 'ok');
    return true;
  }

  function loadProfiles() {
    request('GET', '/api/profiles').then(function (result) {
      if (result.ok) { renderProfiles(result.data.profiles || []); }
    });
  }

  function addProfile() {
    showStatus('profile-status', 'Adding\u2026');
    withBusy('profile-add', function () {
      return request('POST', '/api/admin/profiles', { name: $('profile-new').value })
        .then(function (result) {
          var name = result.data && result.data.profile ? result.data.profile.name : '';
          if (profileResult(result, 'Added ' + name)) { $('profile-new').value = ''; }
        });
    });
  }

  function renameProfile(profile, name) {
    showStatus('profile-status', 'Renaming\u2026');
    request('POST', '/api/admin/profiles/rename', { id: profile.id, name: name })
      .then(function (result) {
        var renamed = result.data && result.data.profile ? result.data.profile.name : '';
        profileResult(result, 'Renamed to ' + renamed);
      });
  }

  function deleteProfile(profile) {
    if (!window.confirm('Delete ' + profile.name + ' and everything it has watched?')) {
      return;
    }
    showStatus('profile-status', 'Deleting\u2026');
    request('POST', '/api/admin/profiles/delete', { id: profile.id })
      .then(function (result) {
        var removed = result.data ? result.data.removed : 0;
        profileResult(result, 'Deleted ' + profile.name + ' (' + removed +
                      (removed === 1 ? ' watch entry)' : ' watch entries)'));
      });
  }

  // -- users & sessions ----------------------------------------------------

  function renderRootCheckboxes(host, dirs, className, selectedRoots, allowAllChecked) {
    if (!host) { return; }
    clear(host);
    var label = document.createElement('label');
    label.textContent = 'Allowed folders';
    host.appendChild(label);
    var selectedMap = {};
    if (selectedRoots && selectedRoots.length) {
      for (var s = 0; s < selectedRoots.length; s++) {
        selectedMap[String(selectedRoots[s])] = true;
      }
    }
    var list = document.createElement('div');
    list.className = 'check-grid';
    for (var i = 0; i < (dirs || []).length; i++) {
      var dir = dirs[i];
      if (!dir || !dir.path) { continue; }
      var wrap = document.createElement('label');
      wrap.className = 'check-pill';
      var cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = className;
      cb.value = dir.path;
      cb.checked = allowAllChecked || !!selectedMap[String(dir.path)];
      var span = document.createElement('span');
      span.textContent = dir.label || dir.path;
      wrap.appendChild(cb);
      wrap.appendChild(span);
      list.appendChild(wrap);
    }
    if (!list.childNodes.length) {
      var empty = document.createElement('p');
      empty.className = 'hint';
      empty.textContent = 'Save media directories on the Library tab first to pick individual folders.';
      host.appendChild(empty);
    } else {
      host.appendChild(list);
    }
  }

  function renderUserRootChoices(dirs) {
    renderRootCheckboxes($('user-new-roots'), dirs, 'user-root-cb', null, true);
  }

  function syncProfilesCard() {
    var card = $('card-profiles');
    if (!card) { return; }
    card.hidden = state.userCount > 0;
  }

  function makeChevronSvg() {
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('width', '16');
    svg.setAttribute('height', '16');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('aria-hidden', 'true');
    var poly = document.createElementNS(ns, 'polyline');
    poly.setAttribute('points', '9 18 15 12 9 6');
    svg.appendChild(poly);
    return svg;
  }

  function renderUsers(users, sessions) {
    state.users = users || [];
    state.sessions = sessions || [];
    state.userCount = state.users.length;
    if ($('tab-users-count')) {
      text($('tab-users-count'), String(state.userCount));
      $('tab-users-count').hidden = state.userCount === 0;
    }
    syncSidebarNodeInfo();
    syncConfigJsonPreview();
    syncProfilesCard();
    var host = $('users-list');
    if (host) {
      clear(host);
      if (!state.users.length) {
        var none = document.createElement('li');
        none.className = 'hint';
        none.textContent = 'No viewer accounts yet. Click Create user to add one (the server Admin account is only for Settings).';
        host.appendChild(none);
      } else {
        for (var i = 0; i < state.users.length; i++) {
          host.appendChild(userRow(state.users[i]));
        }
      }
    }
    renderSessionsGrouped(state.sessions);
    if (sessionModalState.userId != null && !$('sessions-modal').hidden) {
      fillSessionsModal(sessionModalState.userId, sessionModalState.displayName, sessionModalState.username);
    }
  }

  function userRow(user) {
    var li = document.createElement('li');
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'entity-row';

    var main = document.createElement('span');
    main.className = 'entity-main';
    var titleLine = document.createElement('span');
    titleLine.className = 'entity-title-line';
    var nameEl = document.createElement('span');
    nameEl.className = 'entity-name';
    nameEl.textContent = user.display_name || user.username;
    titleLine.appendChild(nameEl);

    var rolePill = document.createElement('span');
    rolePill.className = user.disabled ? 'pill rejected' : 'pill unchecked';
    rolePill.textContent = user.disabled ? 'Disabled' : (user.role || 'member');
    titleLine.appendChild(rolePill);
    main.appendChild(titleLine);

    var meta = document.createElement('span');
    meta.className = 'entity-meta';
    var scope = user.allow_all_dirs ? 'All folders' : ((user.allowed_roots || []).length + ' folder(s)');
    var subText = user.can_download_subtitles === false ? 'Subtitles off' : 'Subtitles on';
    meta.textContent = '@' + user.username + ' \u00b7 ' + scope + ' \u00b7 ' + subText;
    main.appendChild(meta);

    var tail = document.createElement('span');
    tail.className = 'entity-tail';
    tail.appendChild(makeChevronSvg());

    btn.appendChild(main);
    btn.appendChild(tail);
    btn.addEventListener('click', function () { openUserEditModal(user); });
    li.appendChild(btn);
    return li;
  }

  function renderSessionsGrouped(sessions) {
    var sessHost = $('sessions-list');
    if (!sessHost) { return; }
    clear(sessHost);
    if (!sessions || !sessions.length) {
      var emptySess = document.createElement('li');
      emptySess.className = 'hint';
      emptySess.textContent = 'No active viewer sessions.';
      sessHost.appendChild(emptySess);
      return;
    }
    var groups = {};
    var order = [];
    for (var i = 0; i < sessions.length; i++) {
      var s = sessions[i];
      var key = String(s.user_id != null ? s.user_id : s.username);
      if (!groups[key]) {
        groups[key] = {
          user_id: s.user_id,
          username: s.username,
          display_name: s.display_name || s.username,
          items: []
        };
        order.push(key);
      }
      groups[key].items.push(s);
    }
    for (var j = 0; j < order.length; j++) {
      (function (grp) {
        var li = document.createElement('li');
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'entity-row';
        var main = document.createElement('span');
        main.className = 'entity-main';
        var nameEl = document.createElement('span');
        nameEl.className = 'entity-name';
        nameEl.textContent = grp.display_name;
        main.appendChild(nameEl);
        var tail = document.createElement('span');
        tail.className = 'entity-tail';
        var countPill = document.createElement('span');
        countPill.className = 'pill unchecked';
        countPill.textContent = grp.items.length + (grp.items.length === 1 ? ' session' : ' sessions');
        tail.appendChild(countPill);
        tail.appendChild(makeChevronSvg());
        btn.appendChild(main);
        btn.appendChild(tail);
        btn.addEventListener('click', function () {
          openSessionsModal(grp.user_id, grp.display_name, grp.username);
        });
        li.appendChild(btn);
        sessHost.appendChild(li);
      })(groups[order[j]]);
    }
  }

  var sessionModalState = { userId: null, username: '', displayName: '', opener: null };

  function fillSessionsModal(userId, displayName, username) {
    var list = $('sessions-modal-list');
    clear(list);
    text($('sessions-modal-title'), displayName || username || 'Active sessions');
    text($('sessions-modal-sub'), username ? ('@' + username) : '');
    var matched = [];
    for (var i = 0; i < (state.sessions || []).length; i++) {
      var s = state.sessions[i];
      var match = userId != null ? (s.user_id === userId) : (s.username === username);
      if (match) { matched.push(s); }
    }
    var revokeAll = $('sessions-revoke-all');
    if (revokeAll) { revokeAll.disabled = matched.length === 0; }
    if (!matched.length) {
      var empty = document.createElement('li');
      empty.className = 'hint';
      empty.textContent = 'No active sessions for this user.';
      list.appendChild(empty);
      return;
    }
    for (var j = 0; j < matched.length; j++) {
      (function (sess) {
        var row = document.createElement('li');
        row.className = 'sess-detail-row';
        var info = document.createElement('span');
        info.className = 'entity-main';
        var dev = document.createElement('span');
        dev.className = 'entity-name';
        dev.textContent = sess.device_label || 'Browser';
        info.appendChild(dev);
        var meta = document.createElement('span');
        meta.className = 'entity-meta';
        var seen = sess.last_seen_at ? new Date(sess.last_seen_at * 1000).toLocaleString() : 'Active';
        meta.textContent = 'Last active: ' + seen;
        info.appendChild(meta);
        var revoke = document.createElement('button');
        revoke.type = 'button';
        revoke.className = 'btn danger btn-compact';
        revoke.textContent = 'Revoke';
        revoke.addEventListener('click', function () {
          request('POST', '/api/admin/sessions/revoke', { sid: sess.sid }).then(function (result) {
            if (result.ok) {
              showStatus('sessions-modal-status', 'Session revoked', 'ok');
              loadUsers();
            }
          });
        });
        row.appendChild(info);
        row.appendChild(revoke);
        list.appendChild(row);
      })(matched[j]);
    }
  }

  function openSessionsModal(userId, displayName, username) {
    sessionModalState.opener = document.activeElement;
    sessionModalState.userId = userId;
    sessionModalState.displayName = displayName;
    sessionModalState.username = username;
    showStatus('sessions-modal-status', '');
    fillSessionsModal(userId, displayName, username);
    $('sessions-modal').hidden = false;
    $('sessions-modal-close').focus();
  }

  function closeSessionsModal() {
    $('sessions-modal').hidden = true;
    var opener = sessionModalState.opener;
    sessionModalState.userId = null;
    sessionModalState.opener = null;
    if (opener && opener.focus && document.body.contains(opener)) { opener.focus(); }
  }

  function revokeAllForModalUser() {
    if (sessionModalState.userId == null) { return; }
    request('POST', '/api/admin/sessions/revoke', { user_id: sessionModalState.userId }).then(function (result) {
      if (result.ok) {
        showStatus('sessions-modal-status', 'All sessions revoked', 'ok');
        loadUsers();
      } else {
        showStatus('sessions-modal-status', errorText(result, 'Could not revoke sessions'), 'error');
      }
    });
  }

  var userCreateState = { step: 1, opener: null };

  function setUserCreateStep(step) {
    userCreateState.step = step;
    var err = $('user-create-error');
    if (err) { err.hidden = true; err.textContent = ''; }
    var panes = document.querySelectorAll('.ucreate-pane');
    for (var i = 0; i < panes.length; i++) {
      panes[i].hidden = Number(panes[i].getAttribute('data-ucreate-pane')) !== step;
    }
    var steps = document.querySelectorAll('[data-ucreate-step]');
    for (var j = 0; j < steps.length; j++) {
      var n = Number(steps[j].getAttribute('data-ucreate-step'));
      steps[j].classList.toggle('is-active', n === step);
      steps[j].classList.toggle('is-done', n < step);
    }
    $('user-create-back').hidden = step <= 1;
    $('user-create-next').hidden = step >= 3;
    $('user-add').hidden = step < 3;
    if (step === 1) { $('user-new-username').focus(); }
    if (step === 2) { $('user-new-display').focus(); }
  }

  function openUserCreateModal() {
    userCreateState.opener = document.activeElement;
    $('user-new-username').value = '';
    $('user-new-display').value = '';
    $('user-new-password').value = '';
    $('user-new-role').value = 'member';
    $('user-new-subtitles').checked = true;
    $('user-new-all-dirs').checked = true;
    $('user-new-roots').hidden = true;
    renderUserRootChoices(state.mediaDirs || []);
    var cats = document.querySelectorAll('.user-cat');
    for (var i = 0; i < cats.length; i++) { cats[i].checked = true; }
    $('user-create-modal').hidden = false;
    setUserCreateStep(1);
  }

  function closeUserCreateModal() {
    $('user-create-modal').hidden = true;
    var opener = userCreateState.opener;
    userCreateState.opener = null;
    if (opener && opener.focus && document.body.contains(opener)) { opener.focus(); }
  }

  function showUserCreateError(msg) {
    var err = $('user-create-error');
    if (!err) { return; }
    err.textContent = msg;
    err.hidden = false;
  }

  function advanceUserCreateStep() {
    if (userCreateState.step === 1) {
      var uname = $('user-new-username').value.trim();
      var pw = $('user-new-password').value;
      if (!uname) { showUserCreateError('Enter a username.'); $('user-new-username').focus(); return; }
      if (pw.length < 8) { showUserCreateError('Password must be at least 8 characters.'); $('user-new-password').focus(); return; }
      if (!$('user-new-display').value.trim()) {
        $('user-new-display').value = uname.charAt(0).toUpperCase() + uname.slice(1);
      }
      setUserCreateStep(2);
      return;
    }
    if (userCreateState.step === 2) {
      setUserCreateStep(3);
    }
  }

  var userEditState = { user: null, opener: null, holdCtrl: null };

  function cancelHoldDelete() {
    if (userEditState.holdCtrl) { userEditState.holdCtrl.cancel(); }
  }

  function openUserEditModal(user) {
    cancelHoldDelete();
    userEditState.opener = document.activeElement;
    userEditState.user = user;
    var err = $('user-edit-error');
    if (err) { err.hidden = true; err.textContent = ''; }
    text($('user-edit-title'), user.display_name || user.username);
    text($('user-edit-sub'), '@' + user.username);
    $('user-edit-display').value = user.display_name || '';
    $('user-edit-role').value = user.role || 'member';
    $('user-edit-password').value = '';
    $('user-edit-enabled').checked = !user.disabled;
    $('user-edit-subtitles').checked = user.can_download_subtitles !== false;
    var allowAll = user.allow_all_dirs !== false;
    $('user-edit-all-dirs').checked = allowAll;
    $('user-edit-roots').hidden = allowAll;
    renderRootCheckboxes($('user-edit-roots'), state.mediaDirs || [], 'user-edit-root-cb', user.allowed_roots || [], allowAll);
    var allowedCats = {};
    var catsArr = user.allowed_categories || [];
    for (var i = 0; i < catsArr.length; i++) { allowedCats[String(catsArr[i])] = true; }
    var catCbs = document.querySelectorAll('.user-edit-cat');
    for (var j = 0; j < catCbs.length; j++) {
      catCbs[j].checked = !!allowedCats[catCbs[j].value];
    }
    $('user-edit-modal').hidden = false;
    $('user-edit-display').focus();
  }

  function closeUserEditModal() {
    cancelHoldDelete();
    $('user-edit-modal').hidden = true;
    var opener = userEditState.opener;
    userEditState.user = null;
    userEditState.opener = null;
    if (opener && opener.focus && document.body.contains(opener)) { opener.focus(); }
  }

  function saveUserEditModal() {
    var user = userEditState.user;
    if (!user) { return; }
    var allowAll = $('user-edit-all-dirs').checked;
    var rootCbs = document.querySelectorAll('.user-edit-root-cb');
    var roots = [];
    for (var i = 0; i < rootCbs.length; i++) {
      if (rootCbs[i].checked) { roots.push(rootCbs[i].value); }
    }
    var catCbs = document.querySelectorAll('.user-edit-cat');
    var cats = [];
    for (var j = 0; j < catCbs.length; j++) {
      if (catCbs[j].checked) { cats.push(catCbs[j].value); }
    }
    var payload = {
      id: user.id,
      display_name: $('user-edit-display').value.trim(),
      role: $('user-edit-role').value,
      disabled: !$('user-edit-enabled').checked,
      can_download_subtitles: $('user-edit-subtitles').checked,
      allow_all_dirs: allowAll,
      allowed_roots: allowAll ? [] : roots,
      allowed_categories: cats
    };
    var pw = $('user-edit-password').value;
    if (pw) { payload.password = pw; }
    withBusy('user-edit-save', function () {
      return request('POST', '/api/admin/users/update', payload).then(function (result) {
        if (!result.ok) {
          var err = $('user-edit-error');
          err.textContent = errorText(result, 'Could not update user');
          err.hidden = false;
          return;
        }
        closeUserEditModal();
        loadUsers();
        showStatus('user-status', 'Updated ' + user.username, 'ok');
      });
    });
  }

  var unsavedAction = null;

  function openUnsavedModal(onProceed) {
    unsavedAction = onProceed;
    $('unsaved-modal').hidden = false;
    $('unsaved-stay').focus();
  }

  function closeUnsavedModal() {
    $('unsaved-modal').hidden = true;
    unsavedAction = null;
  }

  function loadUsers() {
    request('GET', '/api/admin/users').then(function (result) {
      if (result.ok && result.data) {
        renderUsers(result.data.users || [], result.data.sessions || []);
      }
    });
  }

  function createUser() {
    var allowAll = $('user-new-all-dirs').checked;
    var rootCbs = document.querySelectorAll('.user-root-cb');
    var roots = [];
    for (var i = 0; i < rootCbs.length; i++) {
      if (rootCbs[i].checked) { roots.push(rootCbs[i].value); }
    }
    var catCbs = document.querySelectorAll('.user-cat');
    var cats = [];
    for (var j = 0; j < catCbs.length; j++) {
      if (catCbs[j].checked) { cats.push(catCbs[j].value); }
    }
    withBusy('user-add', function () {
      return request('POST', '/api/admin/users', {
        username: $('user-new-username').value.trim(),
        display_name: $('user-new-display').value.trim(),
        password: $('user-new-password').value,
        role: $('user-new-role').value,
        allow_all_dirs: allowAll,
        allowed_roots: allowAll ? [] : roots,
        allowed_categories: cats,
        can_download_subtitles: !$('user-new-subtitles') || $('user-new-subtitles').checked
      }).then(function (result) {
        if (!result.ok) {
          showUserCreateError(errorText(result, 'Could not create user'));
          return;
        }
        closeUserCreateModal();
        loadUsers();
        loadProfiles();
        showStatus('user-status', 'User created', 'ok');
      });
    });
  }

  // -- encoder self-test & backup ------------------------------------------

  function testEncoder() {
    var choice = $('tc_hwaccel').value;
    showStatus('encoder-status', 'Encoding ten seconds\u2026');
    withBusy('encoder-test', function () {
      return request('POST', '/api/admin/encoder/test', { hwaccel: choice })
        .then(function (result) {
          var data = result.data || {};
          if (!result.ok || !data.ok) {
            var reason = data.detail || errorText(result, 'Failed');
            showStatus('encoder-status', reason +
              (data.encoder ? ' (' + data.encoder + ')' : ''), 'error');
            return;
          }
          showStatus('encoder-status',
            data.encoder + ': ' + data.speed + '\u00d7 real time',
            data.speed >= 1.5 ? 'ok' : 'error');
        });
    });
  }

  function exportSettings() {
    showStatus('backup-status', 'Preparing…');
    // A plain navigation carries the session cookie and keeps the filename
    // the server chose.
    window.location.href = '/api/admin/settings/export';
    showStatus('backup-status', 'Downloaded', 'ok');
  }

  function importSettings(file) {
    if (!file) { return; }
    var reader = new FileReader();
    reader.onload = function () {
      var parsed;
      try {
        parsed = JSON.parse(String(reader.result));
      } catch (e) {
        showStatus('backup-status', 'That file is not settings JSON', 'error');
        return;
      }
      showStatus('backup-status', 'Restoring…');
      request('POST', '/api/admin/settings/import', { settings: parsed })
        .then(function (result) {
          if (!result.ok) {
            showStatus('backup-status', errorText(result, 'Failed'), 'error');
            return;
          }
          showStatus('backup-status', 'Restored', 'ok');
          if (result.data.restart_required && result.data.restart_required.length) {
            showBanner('Restart LiteJelly to apply: ' +
                       result.data.restart_required.join(', ') + '.', 'warn');
          }
          load();
        });
    };
    reader.onerror = function () { showStatus('backup-status', 'Could not read that file', 'error'); };
    reader.readAsText(file);
  }

  var DB_SECRET_CHECKS = [
    ['db-inc-sessions', 'sessions'],
    ['db-inc-passwords', 'passwords'],
    ['db-inc-trackers', 'trackers'],
    ['db-inc-ext-secrets', 'ext_secrets']
  ];

  function selectedBackupSecrets() {
    var out = [];
    for (var i = 0; i < DB_SECRET_CHECKS.length; i++) {
      var box = $(DB_SECRET_CHECKS[i][0]);
      if (box && box.checked) { out.push(DB_SECRET_CHECKS[i][1]); }
    }
    return out;
  }

  function syncDbExportLabel() {
    var btn = $('db-export');
    if (!btn) { return; }
    var picked = selectedBackupSecrets();
    if (!picked.length) {
      btn.textContent = 'Download redacted backup';
    } else if (picked.length === DB_SECRET_CHECKS.length) {
      btn.textContent = 'Download full backup';
    } else {
      btn.textContent = 'Download custom backup';
    }
  }

  function exportDbBackup(forceFull) {
    if (forceFull) {
      if (!window.confirm('Full backups contain password hashes, active login sessions, tracker tokens, and extension secrets. Store this file securely. Continue?')) {
        return;
      }
      showStatus('db-backup-status', 'Preparing full backup…');
      window.location.href = '/api/admin/backup/export?mode=full';
      showStatus('db-backup-status', 'Downloaded full backup', 'ok');
      return;
    }
    var picked = selectedBackupSecrets();
    if (picked.length && !window.confirm('This backup will include sensitive data (' + picked.join(', ') + '). Store it securely. Continue?')) {
      return;
    }
    var url = '/api/admin/backup/export';
    if (picked.length) { url += '?include=' + encodeURIComponent(picked.join(',')); }
    showStatus('db-backup-status', 'Preparing…');
    window.location.href = url;
    showStatus('db-backup-status', picked.length ? 'Downloaded custom backup' : 'Downloaded redacted backup', 'ok');
  }

  function arrayBufferToBase64(buffer) {
    var bytes = new Uint8Array(buffer);
    var binary = '';
    for (var i = 0; i < bytes.length; i += 0x8000) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return window.btoa(binary);
  }

  function importDbBackup(file) {
    if (!file) { return; }
    if (file.size > 24 * 1024 * 1024) {
      showStatus('db-backup-status', 'Backup exceeds 24 MB limit', 'error');
      return;
    }
    if (!window.confirm('Replace current watch history, users, playlists, and bookmarks with this backup? A safety copy is saved first.')) {
      return;
    }
    var reader = new FileReader();
    reader.onload = function () {
      showStatus('db-backup-status', 'Restoring…');
      request('POST', '/api/admin/backup/import', { data: arrayBufferToBase64(reader.result) })
        .then(function (result) {
          if (!result.ok) {
            showStatus('db-backup-status', errorText(result, 'Restore failed'), 'error');
            return;
          }
          showStatus('db-backup-status', 'Database restored', 'ok');
          load();
        });
    };
    reader.onerror = function () { showStatus('db-backup-status', 'Could not read that file', 'error'); };
    reader.readAsArrayBuffer(file);
  }

  function checkForUpdates() {
    var btn = $('updates-check');
    var detail = $('updates-detail');
    if (btn) { btn.disabled = true; }
    showStatus('updates-status', 'Checking…');
    request('GET', '/api/admin/updates?refresh=1').then(function (result) {
      if (btn) { btn.disabled = false; }
      if (!result.ok) {
        showStatus('updates-status', errorText(result, 'Could not check for updates'), 'error');
        if (detail) { detail.hidden = true; }
        return;
      }
      var data = result.data || {};
      if (data.error) {
        showStatus('updates-status', data.error, 'error');
        if (detail) { detail.hidden = true; }
        return;
      }
      if (!data.update_available) {
        var ver = data.version ? ('v' + data.version) : 'LiteJelly';
        var cur = data.current_commit ? (' (' + data.current_commit + ')') : '';
        showStatus('updates-status', ver + cur + ' is up to date.', 'ok');
        if (detail) { detail.hidden = true; clear(detail); }
        return;
      }
      var curVer = data.version ? ('v' + data.version) : '';
      var remVer = data.remote_version ? ('v' + data.remote_version) : '';
      var headline;
      if (curVer && remVer && curVer !== remVer) {
        headline = 'Update available: ' + curVer + ' \u2192 ' + remVer;
      } else {
        var n = data.behind_count || 1;
        headline = n + ' update' + (n === 1 ? '' : 's') + ' available.';
      }
      showStatus('updates-status', headline, 'ok');
      if (detail) {
        clear(detail);
        var changes = data.changes || [];
        if (changes.length) {
          for (var c = 0; c < changes.length; c++) {
            var ch = changes[c];
            var hdr = document.createElement('p');
            hdr.style.margin = '10px 0 4px';
            hdr.style.fontWeight = '600';
            text(hdr, 'v' + ch.version + (ch.date ? (' \u2014 ' + ch.date) : ''));
            detail.appendChild(hdr);
            var cul = document.createElement('ul');
            cul.style.margin = '0 0 6px';
            cul.style.paddingLeft = '20px';
            var notes = ch.notes || [];
            for (var k = 0; k < notes.length; k++) {
              var cli = document.createElement('li');
              text(cli, notes[k]);
              cul.appendChild(cli);
            }
            if (notes.length) { detail.appendChild(cul); }
          }
        } else {
          var ul = document.createElement('ul');
          ul.style.margin = '8px 0 6px';
          ul.style.paddingLeft = '20px';
          var commits = data.commits || [];
          for (var i = 0; i < commits.length; i++) {
            var li = document.createElement('li');
            text(li, commits[i]);
            ul.appendChild(li);
          }
          if (commits.length) { detail.appendChild(ul); }
        }
        var noteEl = document.createElement('p');
        noteEl.style.margin = '6px 0 0';
        text(noteEl, 'Restart with python3 start.py to apply this update.');
        detail.appendChild(noteEl);
        detail.hidden = false;
      }
    });
  }

  // -- logs ----------------------------------------------------------------

  var logTimer = null;

  function setAutoRefresh(on) {
    if (logTimer) {
      window.clearInterval(logTimer);
      logTimer = null;
    }
    if (on) { logTimer = window.setInterval(loadLogs, 4000); }
  }

  function humanBytes(bytes) {
    if (!bytes) { return '0 B'; }
    var units = ['B', 'KB', 'MB', 'GB'];
    var value = bytes;
    var unit = 0;
    while (value >= 1024 && unit < units.length - 1) {
      value /= 1024;
      unit += 1;
    }
    return value.toFixed(unit ? 1 : 0) + ' ' + units[unit];
  }

  function loadLogs() {
    var url = '/api/admin/logs?lines=' + encodeURIComponent($('log-lines').value) +
              '&level=' + encodeURIComponent($('log-filter').value);
    return request('GET', url).then(function (result) {
      if (!result.ok) { return; }
      renderLogs(result.data);
    });
  }

  function renderLogs(data) {
    var view = $('log-view');
    var atBottom = view.scrollTop + view.clientHeight >= view.scrollHeight - 24;
    clear(view);

    var entries = data.entries || [];
    if (!entries.length) {
      var empty = document.createElement('span');
      empty.className = 'log-empty';
      var message;
      if (data.to_file === false) {
        message = 'Logging to a file is turned off.';
      } else if ($('log-filter').value) {
        message = 'No lines match this filter.';
      } else {
        message = 'Nothing recorded yet.';
      }
      empty.appendChild(document.createTextNode(message));
      view.appendChild(empty);
    } else {
      for (var i = 0; i < entries.length; i++) {
        view.appendChild(logLine(entries[i]));
      }
    }

    var meta = [];
    if (data.file) { meta.push(data.file); }
    if (data.exists) { meta.push(humanBytes(data.size)); }
    meta.push(entries.length + (entries.length === 1 ? ' line' : ' lines') + ' shown');
    text($('log-meta'), meta.join(' \u00b7 '));
    text($('log-path'), data.file
      ? 'Written to ' + data.file + ' in the ' + (data.folder || 'logs') +
        ' folder beside server.py.'
      : '');

    if (atBottom) { view.scrollTop = view.scrollHeight; }
  }

  function logLine(entry) {
    var row = document.createElement('span');
    row.className = 'log-line' + (entry.level ? ' lvl-' + entry.level.toLowerCase() : '');
    // textContent throughout: log messages contain filenames from disk.
    var parts = [];
    if (entry.time) { parts.push(entry.time); }
    if (entry.level) { parts.push(pad(entry.level, 7)); }
    if (entry.logger) { parts.push(entry.logger + ':'); }
    parts.push(entry.message);
    row.textContent = parts.join(' ');
    return row;
  }

  function pad(value, width) {
    var out = String(value);
    while (out.length < width) { out += ' '; }
    return out;
  }

  function clearLogs() {
    if (!window.confirm('Clear the log file?')) { return; }
    request('POST', '/api/admin/logs/clear', {}).then(function (result) {
      if (result.ok) { loadLogs(); }
    });
  }

  // -- directory picker ----------------------------------------------------

  var picker = { current: '', target: null, targetInput: null, addNew: false, opener: null, request: 0 };

  function setPickerStatus(message) {
    var status = $('picker-status');
    if (!status) { return; }
    if (!message) {
      status.hidden = true;
      text(status, '');
      return;
    }
    text(status, message);
    status.hidden = false;
  }

  function openPicker(row, targetInput, addNew) {
    picker.target = row || null;
    picker.targetInput = targetInput || null;
    picker.addNew = !!addNew;
    picker.opener = document.activeElement;
    $('picker').hidden = false;
    setPickerStatus('');
    var srcInput = targetInput || (row ? row.querySelector('.dir-path') : null);
    var start = srcInput && srcInput.value.trim() ? srcInput.value : '';
    // Otherwise the box still shows the last visit's path until the listing arrives.
    if ($('picker-jump-input')) { $('picker-jump-input').value = start; }
    loadPicker(start);
    if ($('picker-jump-input')) { $('picker-jump-input').focus(); }
    else { $('picker-cancel').focus(); }
  }

  function loadPicker(path, preserveStatus) {
    var url = '/api/admin/browse';
    if (path) { url += '?path=' + encodeURIComponent(path); }
    if (!preserveStatus) { setPickerStatus(''); }
    var jump = $('picker-jump-input');
    var shown = jump ? jump.value : '';
    var ticket = ++picker.request;

    request('GET', url).then(function (result) {
      // A slower, earlier listing must not replace one asked for since.
      if (ticket !== picker.request) { return; }
      if (!result.ok) {
        var detail = errorText(result, 'Could not open "' + path + '".');
        clear($('picker-list'));
        if (path) {
          setPickerStatus(detail);
          loadPicker('', true);
          return;
        }
        picker.current = '';
        text($('picker-path'), 'Select a root folder or drive');
        setPickerStatus(detail);
        return;
      }
      picker.current = result.data.path || '';
      text($('picker-path'), picker.current || 'Select a root folder or drive');
      // Leave the box alone if something has been typed into it in the meantime.
      if (jump && jump.value === shown) { jump.value = picker.current; }
      var list = $('picker-list');
      var hadFocusInside = list.contains(document.activeElement);
      clear(list);

      if (result.data.parent) {
        appendPickerItem(list, '..  (' + result.data.parent + ')', result.data.parent, true);
      }
      var entries = result.data.entries || [];
      for (var i = 0; i < entries.length; i++) {
        appendPickerItem(list, entries[i].name, entries[i].path, false);
      }
      if (!entries.length) {
        var empty = document.createElement('li');
        empty.className = 'picker-empty';
        text(empty, 'No subfolders here. Click "Use this directory" to select it.');
        list.appendChild(empty);
      }
      $('picker-choose').disabled = !picker.current;
      if (hadFocusInside) {
        var firstItem = list.querySelector('.picker-item');
        var fallbackBtn = $('picker-choose').disabled ? $('picker-cancel') : $('picker-choose');
        (firstItem || fallbackBtn).focus();
      }
    });
  }

  function appendPickerItem(list, label, path, isParent) {
    var fragment = $('tpl-picker-item').content.cloneNode(true);
    var button = fragment.querySelector('.picker-item');
    var icon = document.createElement('span');
    icon.className = 'picker-item-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.appendChild(document.createTextNode(isParent ? '\u2b11' : '\u25b8'));
    button.appendChild(icon);
    var span = document.createElement('span');
    text(span, label);
    button.appendChild(span);
    button.addEventListener('click', function () { loadPicker(path); });
    list.appendChild(fragment);
  }

  function closePicker() {
    var opener = picker.opener;
    $('picker').hidden = true;
    picker.target = null;
    picker.targetInput = null;
    picker.addNew = false;
    picker.opener = null;
    if (opener && typeof opener.focus === 'function' && document.body.contains(opener)) {
      opener.focus();
    }
  }

  // -- session -------------------------------------------------------------

  var setupWizard = {
    step: 1,
    dirs: [],
    adminUsername: ''
  };

  function setStepper(step) {
    setupWizard.step = step;
    var nodes = document.querySelectorAll('#setup-stepper .setup-step');
    for (var i = 0; i < nodes.length; i++) {
      var n = parseInt(nodes[i].getAttribute('data-step'), 10);
      nodes[i].classList.toggle('is-active', n === step);
      nodes[i].classList.toggle('is-done', n < step);
    }
  }

  function renderSetupDirs() {
    var host = $('setup-dirs-list');
    if (!host) { return; }
    clear(host);
    for (var i = 0; i < setupWizard.dirs.length; i++) {
      (function (idx, item) {
        var row = document.createElement('div');
        row.className = 'setup-dir-row';
        var label = document.createElement('div');
        var code = document.createElement('code');
        code.textContent = item.path;
        var kind = document.createElement('span');
        kind.className = 'who';
        kind.textContent = ' (' + (item.content_type || 'mixed') + ')';
        label.appendChild(code);
        label.appendChild(kind);
        var rm = document.createElement('button');
        rm.type = 'button';
        rm.className = 'btn danger';
        rm.style.padding = '5px 10px';
        rm.textContent = 'Remove';
        rm.addEventListener('click', function () {
          setupWizard.dirs.splice(idx, 1);
          renderSetupDirs();
        });
        row.appendChild(label);
        row.appendChild(rm);
        host.appendChild(row);
      })(i, setupWizard.dirs[i]);
    }
  }

  function showGate(which) {
    document.body.classList.remove('is-admin-app');
    $('gate').hidden = false;
    $('main').hidden = true;
    $('who').hidden = true;
    $('sign-out').hidden = true;
    var isWizard = which === 'setup' || which === 'setup-folders' || which === 'setup-viewers';
    if ($('setup-stepper')) { $('setup-stepper').hidden = !isWizard; }
    if ($('gate-card')) { $('gate-card').classList.toggle('is-setup', isWizard); }
    if ($('bar-badge')) { text($('bar-badge'), isWizard ? 'Initial Server Setup' : 'Admin settings'); }
    $('setup-form').hidden = which !== 'setup';
    if ($('setup-step-folders')) { $('setup-step-folders').hidden = which !== 'setup-folders'; }
    if ($('setup-step-viewers')) { $('setup-step-viewers').hidden = which !== 'setup-viewers'; }
    $('setup-remote').hidden = which !== 'setup-remote';
    $('setup-damaged').hidden = which !== 'setup-damaged';
    $('login-form').hidden = which !== 'login';
    var activeEl = $(which === 'setup' ? 'setup-form'
              : which === 'setup-folders' ? 'setup-step-folders'
              : which === 'setup-viewers' ? 'setup-step-viewers' : '');
    if (activeEl) {
      activeEl.classList.remove('lj-panel-enter');
      void activeEl.offsetWidth;
      activeEl.classList.add('lj-panel-enter');
    }
    if (which === 'setup') { setStepper(1); }
    else if (which === 'setup-folders') { setStepper(2); }
    else if (which === 'setup-viewers') { setStepper(3); }
    var focus = which === 'setup' ? 'setup-username'
              : which === 'setup-folders' ? 'setup-dir-path'
              : which === 'setup-viewers' ? 'setup-viewer-username'
              : which === 'login' ? 'login-username' : null;
    if (focus && $(focus)) { $(focus).focus(); }
  }

  function showSettings(username) {
    document.body.classList.add('is-admin-app');
    $('gate').hidden = true;
    $('main').hidden = false;
    if ($('bar-badge')) { text($('bar-badge'), 'Admin settings'); }
    text($('who'), username || '');
    $('who').hidden = !username;
    $('sign-out').hidden = false;
    $('acct-username').value = username || '';
  }

  function refreshSession() {
    return request('GET', '/api/admin/session').then(function (result) {
      var data = result.data || {};
      if (window.LiteJelly && window.LiteJelly.shell && window.LiteJelly.shell.setServerFooter) {
        window.LiteJelly.shell.setServerFooter(data.server_name || 'LiteJelly', data.version || '');
      }
      if (data.state === 'damaged') {
        showGate('setup-damaged');
        return false;
      }
      if (data.state === 'setup') {
        if (data.min_password_length) {
          text($('setup-rule'), 'At least ' + data.min_password_length + ' characters.');
        }
        if (data.server_name && $('setup-server-name')) {
          $('setup-server-name').value = data.server_name;
        }
        if (data.port && $('setup-port')) {
          $('setup-port').value = String(data.port);
        }
        showGate(data.can_set_up_here ? 'setup' : 'setup-remote');
        return false;
      }
      if (data.state === 'login') {
        showGate('login');
        if (data.locked_seconds > 0) {
          gateError('login-error', 'Too many attempts. Try again in ' +
                    (Math.floor(data.locked_seconds / 60) + 1) + ' minutes.');
        }
        return false;
      }
      showSettings(data.username);
      return true;
    });
  }

  function submitSetup(event) {
    event.preventDefault();
    gateError('setup-error', '');
    var password = $('setup-password').value;
    if (password !== $('setup-confirm').value) {
      gateError('setup-error', 'The two passwords do not match.');
      return;
    }
    request('POST', '/api/admin/setup', {
      username: $('setup-username').value,
      password: password
    }).then(function (result) {
      if (!result.ok) {
        gateError('setup-error', errorText(result, 'Could not create the account.'));
        return;
      }
      $('setup-password').value = '';
      $('setup-confirm').value = '';
      setupWizard.adminUsername = result.data.username || 'admin';
      var patch = {};
      var sname = $('setup-server-name') ? $('setup-server-name').value.trim() : '';
      var portVal = $('setup-port') ? parseInt($('setup-port').value, 10) : NaN;
      if (sname) { patch.server_name = sname; }
      if (!isNaN(portVal) && portVal >= 1 && portVal <= 65535) { patch.port = portVal; }
      var saveMeta = Object.keys(patch).length ? request('POST', API, patch) : Promise.resolve({ ok: true });
      saveMeta.then(function () {
        if ($('setup-step-folders')) {
          renderSetupDirs();
          showGate('setup-folders');
        } else {
          showSettings(setupWizard.adminUsername);
          load();
        }
      });
    });
  }

  function addSetupFolderFromInput() {
    if (!$('setup-dir-path')) { return false; }
    var path = $('setup-dir-path').value.trim();
    if (!path) { return false; }
    var kind = $('setup-dir-type') ? $('setup-dir-type').value : 'mixed';
    setupWizard.dirs.push({ path: path, content_type: kind, label: '' });
    $('setup-dir-path').value = '';
    renderSetupDirs();
    return true;
  }

  function saveSetupFolders() {
    gateError('setup-folders-error', '');
    addSetupFolderFromInput();
    if (!setupWizard.dirs.length) {
      showGate('setup-viewers');
      return;
    }
    request('POST', API, { media_dirs: setupWizard.dirs }).then(function (result) {
      if (!result.ok) {
        gateError('setup-folders-error', errorText(result, 'Could not save folders.'));
        return;
      }
      showGate('setup-viewers');
    });
  }

  function submitSetupViewer(event) {
    event.preventDefault();
    gateError('setup-viewer-error', '');
    var uname = $('setup-viewer-username') ? $('setup-viewer-username').value.trim() : '';
    var dname = $('setup-viewer-name') ? $('setup-viewer-name').value.trim() : '';
    var pw = $('setup-viewer-password') ? $('setup-viewer-password').value : '';
    if (!uname && !pw) {
      window.location.href = '/';
      return;
    }
    if (!uname || !pw) {
      gateError('setup-viewer-error', 'Enter both a viewer username and password, or open Admin Console.');
      return;
    }
    request('POST', '/api/admin/users', {
      username: uname,
      display_name: dname || uname,
      password: pw,
      role: 'member',
      allow_all_dirs: true
    }).then(function (result) {
      if (!result.ok) {
        gateError('setup-viewer-error', errorText(result, 'Could not create viewer.'));
        return;
      }
      // Sign the new viewer in here so finishing setup lands in the library, not a login form.
      return request('POST', '/api/auth/login', { username: uname, password: pw }).then(function () {
        $('setup-viewer-password').value = '';
        window.location.href = '/';
      });
    });
  }

  function submitLogin(event) {
    event.preventDefault();
    gateError('login-error', '');
    request('POST', '/api/admin/login', {
      username: $('login-username').value,
      password: $('login-password').value
    }).then(function (result) {
      $('login-password').value = '';
      if (!result.ok) {
        var message = errorText(result, 'Sign in failed.');
        if (result.data && result.data.remaining_attempts != null) {
          message += ' ' + result.data.remaining_attempts + ' attempts left.';
        }
        gateError('login-error', message);
        return;
      }
      showSettings(result.data.username);
      load();
    });
  }

  function performSignOut() {
    request('POST', '/api/admin/logout', {}).then(function () {
      window.location.reload();
    });
  }

  function signOut() {
    if (isDirty()) {
      openUnsavedModal(performSignOut);
      return;
    }
    performSignOut();
  }

  function submitPassword(event) {
    if (event) { event.preventDefault(); }
    showStatus('acct-status', '');
    var next = $('acct-new').value;
    if (next !== $('acct-confirm').value) {
      showStatus('acct-status', 'The two passwords do not match.', 'error');
      return;
    }
    withBusy('acct-save', function () {
      return request('POST', '/api/admin/password', {
        username: $('acct-username').value,
        current_password: $('acct-current').value,
        new_password: next
      }).then(function (result) {
        $('acct-current').value = '';
        $('acct-new').value = '';
        $('acct-confirm').value = '';
        if (!result.ok) {
          showStatus('acct-status', errorText(result, 'Could not update the account.'), 'error');
          return;
        }
        showStatus('acct-status', 'Updated', 'ok');
        showSettings(result.data.username);
      });
    });
  }

  // -- load and save -------------------------------------------------------

  function load() {
    return request('GET', API).then(function (result) {
      if (result.status === 401 || result.status === 403) {
        refreshSession();
        return;
      }
      if (!result.ok) {
        showBanner('Could not load settings.', 'error');
        return;
      }
      state.contentTypes = result.data.content_types || ['mixed'];
      state.presets = result.data.presets || [];
      state.hwaccels = result.data.hwaccels || ['none'];
      state.restartFields = result.data.restart_required_fields || [];
      state.localIp = result.data.local_ip || '';
      $('denied').hidden = true;
      fillStatus(result.data);
      fillForm(result.data.settings || {});
      // Kept in their own file, so they come from their own route.
      loadOpenSubtitles();
      loadProfiles();
      loadUsers();
      loadIdentifyItems();
      loadSuggestions();
      // The remembered tab may have been opened before signing in, when its own data request was refused.
      if (!$('panel-extensions').hidden) { loadExtensions(); }
      if (!$('panel-logs').hidden) { loadLogs(); }
      showStatus('save-status', '');
    });
  }

  function save(event) {
    event.preventDefault();
    showStatus('save-status', 'Saving…');
    showBanner('');
    withBusy('save', function () {
      return request('POST', API, collect()).then(function (result) {
        if (result.status === 401) {
          refreshSession();
          return;
        }
        if (!result.ok) {
          var errors = (result.data && result.data.errors) ||
            [errorText(result, 'Save failed.')];
          showBanner(errors.join(' · '), 'error');
          showStatus('save-status', 'Not saved', 'error');
          return;
        }
        fillForm(result.data.settings || {});
        var notes = [];
        if (result.data.warnings && result.data.warnings.length) {
          notes = notes.concat(result.data.warnings);
        }
        if (result.data.restart_required && result.data.restart_required.length) {
          notes.push('Restart LiteJelly to apply: ' +
                     result.data.restart_required.join(', ') + '.');
        }
        showBanner(notes.join(' '), notes.length ? 'warn' : '');
        showStatus('save-status', 'Saved', 'ok');
      });
    });
  }

  function rescanLibrary() {
    showStatus('rescan-status', 'Rescanning…');
    withBusy('rescan', function () {
      return request('POST', '/api/rescan', {}).then(function (result) {
        if (!result.ok) {
          showStatus('rescan-status', errorText(result, 'Rescan failed'), 'error');
          return;
        }
        window.setTimeout(function () {
          load().then(function () {
            showStatus('rescan-status', 'Done', 'ok');
          });
        }, 1200);
      });
    });
  }

  function init() {
    initTabs();
    var savedCollapse = false;
    try { savedCollapse = window.localStorage.getItem('litejelly_admin_sidebar_collapsed') === '1'; } catch (_e) {}
    setSidebarCollapsed(savedCollapse);
    if ($('sidebar-collapse')) {
      $('sidebar-collapse').addEventListener('click', function () {
        setSidebarCollapsed(!$('settings-layout').classList.contains('is-sidebar-collapsed'));
      });
    }
    ['cfg-gen-hosts', 'cfg-gen-proxies', 'cfg-gen-cert', 'cfg-gen-key', 'host', 'port'].forEach(function (cid) {
      if ($(cid)) { $(cid).addEventListener('input', syncConfigJsonPreview); }
    });
    if ($('host')) { $('host').addEventListener('input', syncSidebarNodeInfo); }
    if ($('server_name')) { $('server_name').addEventListener('input', syncSidebarNodeInfo); }
    if ($('cfg-json-copy')) {
      $('cfg-json-copy').addEventListener('click', function () {
        var content = $('cfg-json-preview').textContent || '';
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(content).then(function () {
            showStatus('cfg-json-status', 'Copied config.json', 'ok');
          }, function () {
            showStatus('cfg-json-status', 'Copy failed — select text above', 'error');
          });
        } else {
          showStatus('cfg-json-status', 'Select text above and copy', 'ok');
        }
      });
    }
    syncConfigJsonPreview();
    syncSidebarNodeInfo();
    $('form').addEventListener('submit', save);
    $('form').addEventListener('input', syncDirtyState);
    $('form').addEventListener('change', syncDirtyState);
    if ($('setup-go-library')) {
      $('setup-go-library').addEventListener('click', function () {
        showPanel('panel-library');
      });
    }
    $('reload').addEventListener('click', function () { load(); });
    $('add-dir').addEventListener('click', function () {
      openDirModal(null);
    });
    if ($('dir-modal-close')) { $('dir-modal-close').addEventListener('click', closeDirModal); }
    if ($('dir-modal-save')) { $('dir-modal-save').addEventListener('click', saveDirModal); }
    if ($('dir-modal-browse')) {
      $('dir-modal-browse').addEventListener('click', function () {
        openPicker(null, $('dir-modal-path'), false);
      });
    }
    if ($('dir-modal')) {
      $('dir-modal').addEventListener('click', function (event) {
        if (event.target === $('dir-modal')) { closeDirModal(); }
      });
    }
    dirModalState.holdCtrl = bindHoldDelete(
      $('dir-modal-delete'),
      $('dir-modal-delete-label'),
      'Hold to delete',
      function () {
        var target = dirModalState.row;
        if (target && target.parentNode) {
          target.parentNode.removeChild(target);
          syncDirtyState();
        }
        closeDirModal();
      }
    );
    $('picker').addEventListener('click', function (event) {
      if (event.target === $('picker')) { closePicker(); }
    });
    if ($('picker-roots')) {
      $('picker-roots').addEventListener('click', function () { loadPicker(''); });
    }
    if ($('picker-jump-go') && $('picker-jump-input')) {
      $('picker-jump-go').addEventListener('click', function () {
        var val = $('picker-jump-input').value;
        loadPicker(val.trim() ? val : '');
      });
      $('picker-jump-input').addEventListener('keydown', function (event) {
        if (event.key === 'Enter') {
          event.preventDefault();
          var val = $('picker-jump-input').value;
          loadPicker(val.trim() ? val : '');
        }
      });
    }
    $('picker-cancel').addEventListener('click', closePicker);
    $('picker-choose').addEventListener('click', function () {
      if (picker.current) {
        if (picker.targetInput) {
          picker.targetInput.value = picker.current;
        } else if (picker.target) {
          picker.target.querySelector('.dir-path').value = picker.current;
          updateDirSummary(picker.target);
          syncDirtyState();
        } else if (picker.addNew) {
          addDirRow({ path: picker.current, content_type: 'mixed', label: '' }, { expanded: true });
          syncDirtyState();
        }
      }
      closePicker();
    });
    $('setup-form').addEventListener('submit', submitSetup);
    if ($('setup-dir-add')) { $('setup-dir-add').addEventListener('click', addSetupFolderFromInput); }
    if ($('setup-dir-browse')) {
      $('setup-dir-browse').addEventListener('click', function () {
        openPicker(null, $('setup-dir-path'));
      });
    }
    if ($('setup-folders-skip')) {
      $('setup-folders-skip').addEventListener('click', function () { showGate('setup-viewers'); });
    }
    if ($('setup-folders-next')) { $('setup-folders-next').addEventListener('click', saveSetupFolders); }
    if ($('setup-step-viewers')) { $('setup-step-viewers').addEventListener('submit', submitSetupViewer); }
    if ($('setup-open-admin')) {
      $('setup-open-admin').addEventListener('click', function () {
        showSettings(setupWizard.adminUsername || 'admin');
        load();
      });
    }
    $('login-form').addEventListener('submit', submitLogin);
    if ($('login-password-toggle') && $('login-password')) {
      $('login-password-toggle').addEventListener('click', function () {
        var pw = $('login-password');
        var show = pw.type === 'password';
        pw.type = show ? 'text' : 'password';
        this.setAttribute('aria-pressed', show ? 'true' : 'false');
        this.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
      });
    }
    $('acct-save').addEventListener('click', submitPassword);
    $('sign-out').addEventListener('click', signOut);
    $('log-refresh').addEventListener('click', loadLogs);
    $('log-clear').addEventListener('click', clearLogs);
    $('log-filter').addEventListener('change', loadLogs);
    $('tmdb_api_key').addEventListener('input', syncProviderStatus);
    $('omdb_api_key').addEventListener('input', syncProviderStatus);
    Object.keys(KEY_FIELDS).forEach(function (provider) {
      var field = KEY_FIELDS[provider];
      $(field.button).addEventListener('click', function () { checkKey(provider, true, { saveOnValid: true }); });
      if ($(field.remove)) {
        $(field.remove).addEventListener('click', function () { removeProviderKey(provider); });
      }
      if ($(field.cancel)) {
        $(field.cancel).addEventListener('click', function () {
          if ($(field.drawer)) { $(field.drawer).hidden = true; }
        });
      }
    });
    document.querySelectorAll('[data-key-toggle]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        toggleKeyDrawer(btn.getAttribute('data-key-toggle'), btn);
      });
    });
    document.querySelectorAll('[data-check-provider]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        checkProviderReachability(btn.getAttribute('data-check-provider'));
      });
    });
    $('id-scope').addEventListener('change', fillIdentifyTargets);
    $('id-target').addEventListener('change', applyIdentifyDefaults);
    $('id-kind').addEventListener('change', syncIdentifyFields);
    $('id-save').addEventListener('click', saveIdentify);
    $('meta-forget').addEventListener('click', forgetShow);
    $('encoder-test').addEventListener('click', testEncoder);
    $('meta-clear').addEventListener('click', clearMetadata);
    if ($('hls-clear')) { $('hls-clear').addEventListener('click', clearHlsCache); }
    if ($('diag-refresh')) { $('diag-refresh').addEventListener('click', function () { loadPlaybackDiag(); }); }
    if ($('diag-clear')) { $('diag-clear').addEventListener('click', clearPlaybackDiag); }
    if ($('image-cache-clear')) { $('image-cache-clear').addEventListener('click', clearImageCache); }
    $('os-save').addEventListener('click', saveOpenSubtitles);
    $('os-test').addEventListener('click', testOpenSubtitles);
    $('os-forget').addEventListener('click', forgetOpenSubtitles);
    $('profile-add').addEventListener('click', addProfile);
    if ($('user-create-open')) { $('user-create-open').addEventListener('click', openUserCreateModal); }
    if ($('user-create-close')) { $('user-create-close').addEventListener('click', closeUserCreateModal); }
    if ($('user-create-back')) {
      $('user-create-back').addEventListener('click', function () {
        if (userCreateState.step > 1) { setUserCreateStep(userCreateState.step - 1); }
      });
    }
    if ($('user-create-next')) { $('user-create-next').addEventListener('click', advanceUserCreateStep); }
    if ($('user-create-modal')) {
      $('user-create-modal').addEventListener('click', function (ev) {
        if (ev.target === $('user-create-modal')) { closeUserCreateModal(); }
      });
    }
    if ($('user-add')) { $('user-add').addEventListener('click', createUser); }
    if ($('user-new-all-dirs')) {
      $('user-new-all-dirs').addEventListener('change', function () {
        $('user-new-roots').hidden = this.checked;
      });
    }
    if ($('user-edit-close')) { $('user-edit-close').addEventListener('click', closeUserEditModal); }
    if ($('user-edit-save')) { $('user-edit-save').addEventListener('click', saveUserEditModal); }
    if ($('user-edit-all-dirs')) {
      $('user-edit-all-dirs').addEventListener('change', function () {
        $('user-edit-roots').hidden = this.checked;
      });
    }
    if ($('user-edit-modal')) {
      $('user-edit-modal').addEventListener('click', function (ev) {
        if (ev.target === $('user-edit-modal')) { closeUserEditModal(); }
      });
    }
    userEditState.holdCtrl = bindHoldDelete(
      $('user-edit-delete'),
      $('user-edit-delete-label'),
      'Hold to delete',
      function () {
        var target = userEditState.user;
        if (!target) { return; }
        request('POST', '/api/admin/users/delete', { id: target.id }).then(function (result) {
          if (!result.ok) {
            var err = $('user-edit-error');
            err.textContent = errorText(result, 'Delete failed');
            err.hidden = false;
            return;
          }
          closeUserEditModal();
          loadUsers();
          loadProfiles();
          showStatus('user-status', 'Deleted ' + target.username, 'ok');
        });
      }
    );
    extEditState.holdCtrl = bindHoldDelete(
      $('ext-edit-uninstall'),
      $('ext-edit-uninstall-label'),
      'Hold to uninstall',
      function () {
        var target = extEditState.ext;
        if (!target) { return; }
        request('POST', '/api/admin/extensions/uninstall', { ext_id: target.id }).then(function (result) {
          if (result.ok) {
            closeExtEditModal();
            showStatus('ext-installed-status', 'Uninstalled ' + target.name, 'ok');
            extApplyPayload(result);
          } else {
            showStatus('ext-edit-status', errorText(result, 'Uninstall failed'), 'error');
          }
        });
      }
    );
    if ($('ext-edit-close')) { $('ext-edit-close').addEventListener('click', closeExtEditModal); }
    if ($('ext-edit-modal')) {
      $('ext-edit-modal').addEventListener('click', function (ev) {
        if (ev.target === $('ext-edit-modal')) { closeExtEditModal(); }
      });
    }
    if ($('ext-edit-enabled')) {
      $('ext-edit-enabled').addEventListener('change', function () {
        var target = extEditState.ext;
        if (!target) { return; }
        var next = this.checked;
        showStatus('ext-edit-status', 'Saving\u2026');
        request('POST', '/api/admin/extensions/toggle', {
          ext_id: target.id,
          enabled: next
        }).then(function (result) {
          if (result.ok) {
            target.enabled = next;
            showStatus('ext-edit-status', next ? 'Enabled' : 'Disabled', 'ok');
            extApplyPayload(result);
          } else {
            showStatus('ext-edit-status', errorText(result, 'Update failed'), 'error');
          }
        });
      });
    }
    if ($('sessions-modal-close')) { $('sessions-modal-close').addEventListener('click', closeSessionsModal); }
    if ($('sessions-revoke-all')) { $('sessions-revoke-all').addEventListener('click', revokeAllForModalUser); }
    if ($('sessions-modal')) {
      $('sessions-modal').addEventListener('click', function (ev) {
        if (ev.target === $('sessions-modal')) { closeSessionsModal(); }
      });
    }
    var backLink = document.querySelector('.bar-nav-btn');
    if (backLink) {
      backLink.addEventListener('click', function (ev) {
        if (isDirty()) {
          ev.preventDefault();
          var href = backLink.getAttribute('href') || '/';
          openUnsavedModal(function () { window.location.href = href; });
        }
      });
    }
    if ($('unsaved-stay')) { $('unsaved-stay').addEventListener('click', closeUnsavedModal); }
    if ($('unsaved-discard')) {
      $('unsaved-discard').addEventListener('click', function () {
        var go = unsavedAction;
        state.savedSnapshot = JSON.stringify(collect());
        closeUnsavedModal();
        if (go) { go(); }
      });
    }
    if ($('unsaved-save')) {
      $('unsaved-save').addEventListener('click', function () {
        var go = unsavedAction;
        request('POST', API, collect()).then(function (result) {
          if (!result.ok) {
            closeUnsavedModal();
            var errors = (result.data && result.data.errors) || [errorText(result, 'Save failed.')];
            showBanner(errors.join(' \u00b7 '), 'error');
            return;
          }
          fillForm(result.data.settings || {});
          closeUnsavedModal();
          if (go) { go(); }
        });
      });
    }
    window.addEventListener('beforeunload', function (ev) {
      if (isDirty()) {
        ev.preventDefault();
        ev.returnValue = '';
      }
    });
    $('profile-new').addEventListener('keydown', function (event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        addProfile();
      }
    });
    $('settings-export').addEventListener('click', exportSettings);
    $('settings-import').addEventListener('click', function () {
      $('settings-file').click();
    });
    $('settings-file').addEventListener('change', function () {
      importSettings(this.files && this.files[0]);
      this.value = '';
    });
    wireSimpleModal('net-modal', 'net-modal-open', 'net-modal-close', 'server_name');
    if ($('net-modal-done')) {
      $('net-modal-done').addEventListener('click', function () { closeSimpleModal('net-modal'); });
    }
    if ($('net-modal')) {
      $('net-modal').addEventListener('input', syncDirtyState);
      $('net-modal').addEventListener('change', syncDirtyState);
    }
    wireSimpleModal('acct-modal', 'acct-modal-open', 'acct-modal-close', 'acct-current');
    wireSimpleModal('db-backup-modal', 'db-backup-open', 'db-backup-close', 'db-export');
    wireSimpleModal('os-modal', 'os-modal-open', 'os-modal-close', 'os_api_key');
    wireSimpleModal('ext-repo-modal', 'ext-repo-open', 'ext-repo-close', 'ext-repo-url');
    wireSimpleModal('ext-feed-modal', 'ext-feed-open', 'ext-feed-close', 'ext-feed-url');
    if ($('db-inc-all')) {
      $('db-inc-all').addEventListener('click', function () { setAllDbSecretChecks(true); });
    }
    if ($('db-inc-none')) {
      $('db-inc-none').addEventListener('click', function () { setAllDbSecretChecks(false); });
    }
    $('db-export').addEventListener('click', function () { exportDbBackup(false); });
    if ($('db-export-full')) {
      $('db-export-full').addEventListener('click', function () { exportDbBackup(true); });
    }
    for (var i = 0; i < DB_SECRET_CHECKS.length; i++) {
      var chk = $(DB_SECRET_CHECKS[i][0]);
      if (chk) { chk.addEventListener('change', syncDbExportLabel); }
    }
    syncDbExportLabel();
    $('db-import').addEventListener('click', function () {
      $('db-file').click();
    });
    $('db-file').addEventListener('change', function () {
      importDbBackup(this.files && this.files[0]);
      this.value = '';
    });
    if ($('updates-check')) { $('updates-check').addEventListener('click', checkForUpdates); }
    $('log-lines').addEventListener('change', loadLogs);
    $('log-auto').addEventListener('change', function () {
      setAutoRefresh(this.checked && !$('panel-logs').hidden);
    });
    $('rescan').addEventListener('click', rescanLibrary);
    if ($('ext-repo-add')) { $('ext-repo-add').addEventListener('click', addExtRepo); }
    if ($('ext-zip-install')) { $('ext-zip-install').addEventListener('click', installExtZip); }
    if ($('ext-feed-install')) { $('ext-feed-install').addEventListener('click', installCustomFeed); }
    if ($('ext-install-all')) {
      $('ext-install-all').addEventListener('click', function () { extSetInstallCheckboxes(true); });
    }
    if ($('ext-install-none')) {
      $('ext-install-none').addEventListener('click', function () { extSetInstallCheckboxes(false); });
    }
    document.addEventListener('keydown', function (event) {
      if (event.key !== 'Escape') { return; }
      if (!$('picker').hidden) { closePicker(); }
      else if (closeAnySimpleModal()) { /* closed modal */ }
      else if (!$('ext-edit-modal').hidden) { closeExtEditModal(); }
      else if (!$('dir-modal').hidden) { closeDirModal(); }
      else if (!$('unsaved-modal').hidden) { closeUnsavedModal(); }
      else if (!$('sessions-modal').hidden) { closeSessionsModal(); }
      else if (!$('user-edit-modal').hidden) { closeUserEditModal(); }
      else if (!$('user-create-modal').hidden) { closeUserCreateModal(); }
    });

    refreshSession().then(function (signedIn) {
      if (signedIn) { load(); }
    });
  }

  // -- extensions management ----------------------------------------------

  var extState = {
    repos: [],
    installed: [],
    available: [],
    dependencies: {},
    users: [],
    profiles: []
  };

  function extRenderProfileList() {
    var box = $('ext-install-access');
    if (!box) { return; }
    clear(box);
    var items = (extState.users && extState.users.length) ? extState.users : extState.profiles;
    if (!items || !items.length) {
      var empty = document.createElement('span');
      empty.className = 'hint';
      text(empty, 'Default profile will receive access.');
      box.appendChild(empty);
      return;
    }
    for (var i = 0; i < items.length; i++) {
      var item = items[i];
      var pid = item.profile_id != null ? item.profile_id : item.id;
      var labelText = item.display_name || item.username || item.name || ('Profile ' + pid);
      var lbl = document.createElement('label');
      lbl.className = 'ext-access-item';
      var cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = 'ext-install-profile-cb';
      cb.value = String(pid);
      cb.checked = true;
      lbl.appendChild(cb);
      lbl.appendChild(document.createTextNode(labelText));
      box.appendChild(lbl);
    }
  }

  function extSelectedInstallProfiles() {
    var box = $('ext-install-access');
    if (!box) { return null; }
    var cbs = box.querySelectorAll('.ext-install-profile-cb');
    if (!cbs.length) { return null; }
    var out = [];
    for (var i = 0; i < cbs.length; i++) {
      if (cbs[i].checked) { out.push(Number(cbs[i].value)); }
    }
    return out;
  }

  function extRenderDeps() {
    var box = $('ext-deps-list');
    if (!box) { return; }
    clear(box);
    var deps = extState.dependencies || {};
    var names = Object.keys(deps);
    for (var i = 0; i < names.length; i++) {
      var name = names[i];
      var info = deps[name] || {};
      var row = document.createElement('div');
      row.className = 'ext-dep-row';
      var left = document.createElement('div');
      var strong = document.createElement('strong');
      text(strong, name);
      left.appendChild(strong);
      var sub = document.createElement('div');
      sub.className = 'ext-card-meta';
      text(sub, (info.purpose || '') + (info.installed ? '' : ' (' + info.install_hint + ')'));
      left.appendChild(sub);
      var pill = document.createElement('span');
      pill.className = 'pill ' + (info.installed ? 'ready' : 'unchecked');
      text(pill, info.installed ? ('Installed' + (info.version ? ' v' + info.version : '')) : 'Optional');
      row.appendChild(left);
      row.appendChild(pill);
      box.appendChild(row);
    }
  }

  function extSetInstallCheckboxes(checked) {
    var box = $('ext-install-access');
    if (!box) { return; }
    var cbs = box.querySelectorAll('.ext-install-profile-cb');
    for (var i = 0; i < cbs.length; i++) { cbs[i].checked = !!checked; }
  }

  function extSetCardStatus(node, msg, kind) {
    if (!node) { return; }
    node.className = 'ext-card-status' + (kind ? ' ' + kind : '');
    text(node, msg || '');
  }

  function extRenderRepos() {
    var box = $('ext-repo-list');
    if (!box) { return; }
    clear(box);
    if (!extState.repos.length) {
      var none = document.createElement('p');
      none.className = 'hint';
      text(none, 'No extension repositories added yet.');
      box.appendChild(none);
      return;
    }
    for (var i = 0; i < extState.repos.length; i++) {
      (function (repo) {
        var card = document.createElement('div');
        card.className = 'ext-card-row';
        var head = document.createElement('div');
        head.className = 'ext-card-head';
        var left = document.createElement('div');
        left.className = 'ext-card-info';
        var title = document.createElement('strong');
        text(title, repo.name || repo.id);
        left.appendChild(title);
        var meta = document.createElement('div');
        meta.className = 'ext-card-meta';
        var count = (repo.manifest && repo.manifest.packages) ? repo.manifest.packages.length : 0;
        text(meta, repo.url + ' · ' + count + (count === 1 ? ' package' : ' packages'));
        left.appendChild(meta);
        var btns = document.createElement('div');
        btns.className = 'actions';
        var syncBtn = document.createElement('button');
        syncBtn.type = 'button';
        syncBtn.className = 'btn';
        text(syncBtn, 'Sync');
        syncBtn.addEventListener('click', function () {
          showStatus('ext-repo-status', 'Syncing ' + (repo.name || repo.id) + '…');
          request('POST', '/api/admin/extensions/repo', { action: 'sync', repo_id: repo.id }).then(function (result) {
            if (!result.ok) { showStatus('ext-repo-status', errorText(result, 'Sync failed.'), 'error'); return; }
            showStatus('ext-repo-status', 'Synced ' + (repo.name || repo.id) + '.', 'ok');
            extApplyPayload(result);
          });
        });
        var delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'btn danger';
        text(delBtn, 'Remove');
        delBtn.addEventListener('click', function () {
          request('POST', '/api/admin/extensions/repo', { action: 'delete', repo_id: repo.id }).then(extApplyPayload);
        });
        btns.appendChild(syncBtn);
        btns.appendChild(delBtn);
        head.appendChild(left);
        head.appendChild(btns);
        card.appendChild(head);
        if (repo.last_error) {
          var errBox = document.createElement('div');
          errBox.className = 'ext-warn-box';
          text(errBox, 'Last sync error: ' + repo.last_error);
          card.appendChild(errBox);
        }
        box.appendChild(card);
      })(extState.repos[i]);
    }
  }

  function extRenderAvailable() {
    var box = $('ext-available-list');
    var wrap = $('ext-available-wrap');
    if (!box) { return; }
    clear(box);
    if (wrap) { wrap.hidden = !extState.available.length; }
    if (!extState.available.length) {
      return;
    }
    for (var i = 0; i < extState.available.length; i++) {
      (function (pkg) {
        var row = document.createElement('div');
        row.className = 'ext-card-row';
        var head = document.createElement('div');
        head.className = 'ext-card-head';
        var left = document.createElement('div');
        left.className = 'ext-card-info';
        var heading = document.createElement('div');
        heading.className = 'ext-card-heading';
        var title = document.createElement('strong');
        text(title, pkg.name);
        heading.appendChild(title);
        var ver = document.createElement('span');
        ver.className = 'ext-ver-badge';
        text(ver, 'v' + pkg.version);
        heading.appendChild(ver);
        if (pkg.installed) {
          var pill = document.createElement('span');
          pill.className = 'pill ready';
          text(pill, 'Installed' + (pkg.installed_version ? ' v' + pkg.installed_version : ''));
          heading.appendChild(pill);
        }
        left.appendChild(heading);
        var meta = document.createElement('div');
        meta.className = 'ext-card-meta';
        text(meta, (pkg.lang || 'en').toUpperCase() + ' · ' + pkg.repo_name + (pkg.description ? ' · ' + pkg.description : ''));
        left.appendChild(meta);
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn ' + (pkg.installed ? '' : 'primary');
        text(btn, pkg.installed ? 'Update / Reinstall' : 'Install');
        btn.addEventListener('click', function () {
          var payload = {
            action: 'repo',
            repo_id: pkg.repo_id,
            ext_id: pkg.id,
            allowed_profile_ids: extSelectedInstallProfiles()
          };
          if (!pkg.sha256) {
            var warnMsg = 'Warning: "' + pkg.name + '" has no SHA-256 checksum.\n' +
              'Extensions run unsandboxed Python code with full access to this server.\n\n' +
              'Install this unverified extension anyway?';
            if (!window.confirm(warnMsg)) { return; }
            payload.allow_unverified = true;
          }
          showStatus('ext-install-status', 'Installing ' + pkg.name + '…');
          request('POST', '/api/admin/extensions/install', payload).then(function (result) {
            if (!result.ok) {
              showStatus('ext-install-status', errorText(result, 'Install failed.'), 'error');
              return;
            }
            showStatus('ext-install-status', 'Installed ' + pkg.name, 'ok');
            extApplyPayload(result);
          });
        });
        head.appendChild(left);
        head.appendChild(btn);
        row.appendChild(head);
        if (pkg.missing_dependencies && pkg.missing_dependencies.length) {
          var warn = document.createElement('div');
          warn.className = 'ext-warn-box';
          text(warn, 'Requires optional pip package: ' + pkg.missing_dependencies.map(function (d) { return d.install_hint; }).join(' ; '));
          row.appendChild(warn);
        }
        box.appendChild(row);
      })(extState.available[i]);
    }
  }

  var extEditState = { ext: null, opener: null, holdCtrl: null };

  function closeExtEditModal() {
    if (extEditState.holdCtrl) { extEditState.holdCtrl.cancel(); }
    $('ext-edit-modal').hidden = true;
    var opener = extEditState.opener;
    extEditState.ext = null;
    extEditState.opener = null;
    if (opener && opener.focus && document.body.contains(opener)) { opener.focus(); }
  }

  function openExtEditModal(ext) {
    if (extEditState.holdCtrl) { extEditState.holdCtrl.cancel(); }
    extEditState.ext = ext;
    extEditState.opener = document.activeElement;
    text($('ext-edit-title'), ext.name);
    text($('ext-edit-sub'), ext.id + ' \u00b7 v' + ext.version + ' \u00b7 ' + (ext.lang || 'en').toUpperCase());
    $('ext-edit-enabled').checked = !!ext.enabled;
    showStatus('ext-edit-status', '');

    var warnHost = $('ext-edit-warnings');
    clear(warnHost);
    var hasMissingDeps = !!(ext.missing_dependencies && ext.missing_dependencies.length);
    if (hasMissingDeps) {
      var depWarn = document.createElement('div');
      depWarn.className = 'ext-warn-box';
      text(depWarn, 'Needs optional package: ' + ext.missing_dependencies.map(function (d) { return d.install_hint; }).join(' \u00b7 '));
      warnHost.appendChild(depWarn);
    } else if (ext.load_error) {
      var errWarn = document.createElement('div');
      errWarn.className = 'ext-warn-box';
      text(errWarn, ext.load_error);
      warnHost.appendChild(errWarn);
    }

    var body = $('ext-edit-body');
    clear(body);
    var profiles = (extState.users && extState.users.length) ? extState.users : extState.profiles;
    if (profiles && profiles.length) {
      var accessBlock = document.createElement('div');
      accessBlock.className = 'ext-section-block';
      var accessHead = document.createElement('div');
      accessHead.className = 'ext-section-head';
      var labelLead = document.createElement('span');
      labelLead.className = 'ext-section-label';
      text(labelLead, 'Viewer access');
      accessHead.appendChild(labelLead);
      var cbs = [];
      if (profiles.length > 1) {
        var qLinks = document.createElement('div');
        qLinks.className = 'ext-quick-links';
        var allBtn = document.createElement('button');
        allBtn.type = 'button';
        allBtn.className = 'ext-link-btn';
        text(allBtn, 'All');
        allBtn.addEventListener('click', function () {
          for (var a = 0; a < cbs.length; a++) { cbs[a].checked = true; }
        });
        var noneBtn = document.createElement('button');
        noneBtn.type = 'button';
        noneBtn.className = 'ext-link-btn';
        text(noneBtn, 'None');
        noneBtn.addEventListener('click', function () {
          for (var n = 0; n < cbs.length; n++) { cbs[n].checked = false; }
        });
        qLinks.appendChild(allBtn);
        qLinks.appendChild(noneBtn);
        accessHead.appendChild(qLinks);
      }
      accessBlock.appendChild(accessHead);

      var accessBar = document.createElement('div');
      accessBar.className = 'ext-access-row';
      for (var j = 0; j < profiles.length; j++) {
        var prof = profiles[j];
        var pid = prof.profile_id != null ? prof.profile_id : prof.id;
        var lbl = document.createElement('label');
        lbl.className = 'ext-access-item';
        var cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.value = String(pid);
        cb.checked = !!(ext.user_access && ext.user_access[String(pid)]);
        cbs.push(cb);
        lbl.appendChild(cb);
        lbl.appendChild(document.createTextNode(prof.display_name || prof.username || prof.name || ('Profile ' + pid)));
        accessBar.appendChild(lbl);
      }
      accessBlock.appendChild(accessBar);

      var accessFoot = document.createElement('div');
      accessFoot.className = 'ext-section-foot';
      var accessStatus = document.createElement('span');
      accessStatus.className = 'ext-card-status';
      var saveAccessBtn = document.createElement('button');
      saveAccessBtn.type = 'button';
      saveAccessBtn.className = 'btn';
      text(saveAccessBtn, 'Save access');
      saveAccessBtn.addEventListener('click', function () {
        var allowed = [];
        for (var k = 0; k < cbs.length; k++) {
          if (cbs[k].checked) { allowed.push(Number(cbs[k].value)); }
        }
        extSetCardStatus(accessStatus, 'Saving\u2026');
        request('POST', '/api/admin/extensions/toggle', {
          ext_id: ext.id,
          allowed_profile_ids: allowed
        }).then(function (result) {
          if (result.ok) {
            extSetCardStatus(accessStatus, 'Access saved', 'ok');
            showStatus('ext-installed-status', 'Updated access for ' + ext.name, 'ok');
            extApplyPayload(result);
          } else {
            extSetCardStatus(accessStatus, errorText(result, 'Save failed.'), 'error');
          }
        });
      });
      accessFoot.appendChild(accessStatus);
      accessFoot.appendChild(saveAccessBtn);
      accessBlock.appendChild(accessFoot);
      body.appendChild(accessBlock);
    }

    if (ext.settings_schema && ext.settings_schema.length) {
      var settingsBox = document.createElement('div');
      settingsBox.className = 'ext-settings-box';
      var settingsHead = document.createElement('div');
      settingsHead.className = 'ext-section-head';
      var settingsTitle = document.createElement('span');
      settingsTitle.className = 'ext-section-label';
      text(settingsTitle, 'Extension settings');
      settingsHead.appendChild(settingsTitle);
      settingsBox.appendChild(settingsHead);

      var settingsGrid = document.createElement('div');
      settingsGrid.className = 'ext-settings-grid';
      var inputs = [];
      for (var s = 0; s < ext.settings_schema.length; s++) {
        var field = ext.settings_schema[s];
        var fWrap = document.createElement('label');
        fWrap.className = 'ext-setting-field';
        var fLabel = document.createElement('span');
        fLabel.className = 'ext-setting-label';
        text(fLabel, field.label || field.key);
        fWrap.appendChild(fLabel);

        var currentVal = (ext.settings && ext.settings[field.key] != null) ? ext.settings[field.key] : (field.default || '');
        var control;
        if (field.kind === 'select') {
          control = document.createElement('select');
          var opts = field.options || [];
          for (var o = 0; o < opts.length; o++) {
            var optEl = document.createElement('option');
            optEl.value = opts[o].value;
            text(optEl, opts[o].label || opts[o].value);
            if (String(currentVal) === String(opts[o].value)) { optEl.selected = true; }
            control.appendChild(optEl);
          }
        } else if (field.kind === 'toggle') {
          control = document.createElement('input');
          control.type = 'checkbox';
          control.className = 'toggle-input';
          control.checked = !!currentVal;
        } else {
          control = document.createElement('input');
          control.type = field.kind === 'password' ? 'password' : (field.kind === 'url' ? 'url' : 'text');
          control.value = field.secret ? '' : String(currentVal);
          if (field.secret && ext.secret_set && ext.secret_set[field.key]) {
            control.placeholder = 'Saved \u2014 leave blank to keep';
          }
        }
        control.dataset.settingKey = field.key;
        control.dataset.settingKind = field.kind || 'text';
        fWrap.appendChild(control);
        if (field.help_text) {
          var helpEl = document.createElement('span');
          helpEl.className = 'ext-card-meta';
          text(helpEl, field.help_text);
          fWrap.appendChild(helpEl);
        }
        inputs.push(control);
        settingsGrid.appendChild(fWrap);
      }
      settingsBox.appendChild(settingsGrid);

      var settingsFoot = document.createElement('div');
      settingsFoot.className = 'ext-section-foot';
      var settingsStatus = document.createElement('span');
      settingsStatus.className = 'ext-card-status';
      var saveSettingsBtn = document.createElement('button');
      saveSettingsBtn.type = 'button';
      saveSettingsBtn.className = 'btn primary';
      text(saveSettingsBtn, 'Save settings');
      saveSettingsBtn.addEventListener('click', function () {
        var payload = {};
        for (var c = 0; c < inputs.length; c++) {
          var el = inputs[c];
          payload[el.dataset.settingKey] = el.dataset.settingKind === 'toggle' ? !!el.checked : el.value;
        }
        extSetCardStatus(settingsStatus, 'Saving\u2026');
        request('POST', '/api/admin/extensions/toggle', {
          ext_id: ext.id,
          settings: payload
        }).then(function (result) {
          if (result.ok) {
            extSetCardStatus(settingsStatus, 'Settings saved', 'ok');
            showStatus('ext-installed-status', 'Saved settings for ' + ext.name, 'ok');
            extApplyPayload(result);
          } else {
            extSetCardStatus(settingsStatus, errorText(result, 'Could not save settings.'), 'error');
          }
        });
      });
      settingsFoot.appendChild(settingsStatus);
      settingsFoot.appendChild(saveSettingsBtn);
      settingsBox.appendChild(settingsFoot);
      body.appendChild(settingsBox);
    }

    if (ext.playback_defaults) {
      var pd = ext.playback_defaults;
      var pdParts = [];
      if (pd.server_id) { pdParts.push('server: ' + pd.server_id); }
      if (pd.audio_type) { pdParts.push('audio: ' + pd.audio_type.toUpperCase()); }
      if (pd.quality) { pdParts.push('quality: ' + pd.quality); }
      if (pd.direct_play && pd.direct_play !== 'auto') { pdParts.push('mode: ' + pd.direct_play); }
      if (pdParts.length) {
        var pdLine = document.createElement('p');
        pdLine.className = 'hint';
        text(pdLine, 'Default playback: ' + pdParts.join(' \u00b7 ') + ' (viewers can override in /extensions \u2192 Settings)');
        body.appendChild(pdLine);
      }
    }

    $('ext-edit-modal').hidden = false;
    $('ext-edit-close').focus();
  }

  function extRenderInstalled() {
    var box = $('ext-installed-list');
    var countBadge = $('tab-ext-count');
    if (countBadge) {
      text(countBadge, String(extState.installed.length));
      countBadge.hidden = extState.installed.length === 0;
    }
    if (!box) { return; }
    clear(box);
    if (!extState.installed.length) {
      var none = document.createElement('p');
      none.className = 'hint';
      text(none, 'No extensions installed yet. Add a repository or upload a bundle below.');
      box.appendChild(none);
      return;
    }
    for (var i = 0; i < extState.installed.length; i++) {
      (function (ext) {
        var row = document.createElement('div');
        row.className = 'ext-card-row';
        var head = document.createElement('div');
        head.className = 'ext-card-head';
        var left = document.createElement('div');
        left.className = 'ext-card-info';
        var heading = document.createElement('div');
        heading.className = 'ext-card-heading';
        var title = document.createElement('strong');
        text(title, ext.name);
        heading.appendChild(title);
        var ver = document.createElement('span');
        ver.className = 'ext-ver-badge';
        text(ver, 'v' + ext.version);
        heading.appendChild(ver);
        var hasMissingDeps = !!(ext.missing_dependencies && ext.missing_dependencies.length);
        if (hasMissingDeps || ext.load_error) {
          var warnPill = document.createElement('span');
          warnPill.className = 'pill needs-key';
          text(warnPill, hasMissingDeps ? 'Missing deps' : 'Error');
          heading.appendChild(warnPill);
        }
        left.appendChild(heading);
        var meta = document.createElement('div');
        meta.className = 'ext-card-meta';
        text(meta, (ext.lang || 'en').toUpperCase() + (ext.description ? ' \u00b7 ' + ext.description : ''));
        left.appendChild(meta);

        var controls = document.createElement('div');
        controls.className = 'ext-card-controls';
        var toggle = document.createElement('input');
        toggle.type = 'checkbox';
        toggle.className = 'toggle-input';
        toggle.checked = !!ext.enabled;
        toggle.setAttribute('aria-label', (ext.enabled ? 'Disable ' : 'Enable ') + ext.name);
        toggle.addEventListener('change', function () {
          request('POST', '/api/admin/extensions/toggle', {
            ext_id: ext.id,
            enabled: this.checked
          }).then(extApplyPayload);
        });
        var editBtn = document.createElement('button');
        editBtn.type = 'button';
        editBtn.className = 'dir-icon-btn ext-edit-btn';
        editBtn.setAttribute('aria-label', 'Edit ' + ext.name);
        editBtn.setAttribute('title', 'Edit ' + ext.name);
        editBtn.appendChild(makeEditSvg());
        editBtn.addEventListener('click', function () { openExtEditModal(ext); });
        controls.appendChild(toggle);
        controls.appendChild(editBtn);

        head.appendChild(left);
        head.appendChild(controls);
        row.appendChild(head);
        box.appendChild(row);
      })(extState.installed[i]);
    }
  }

  function extApplyPayload(result) {
    if (!result || !result.ok) { return; }
    var d = result.data || {};
    extState.repos = d.repos || [];
    extState.installed = d.installed || [];
    extState.available = d.available || [];
    extState.dependencies = d.dependencies || extState.dependencies;
    if (d.users) { extState.users = d.users; }
    if (d.profiles) { extState.profiles = d.profiles; }
    extRenderDeps();
    extRenderProfileList();
    extRenderRepos();
    extRenderAvailable();
    extRenderInstalled();
  }

  function loadExtensions() {
    request('GET', '/api/admin/extensions').then(function (result) {
      if (result.ok) { extApplyPayload(result); }
    });
  }

  function addExtRepo() {
    var url = ($('ext-repo-url').value || '').trim();
    var name = ($('ext-repo-name').value || '').trim();
    if (!url) { showStatus('ext-repo-status', 'Enter a repository JSON URL.', 'error'); return; }
    showStatus('ext-repo-status', 'Syncing repo…');
    withBusy('ext-repo-add', function () {
      return request('POST', '/api/admin/extensions/repo', { action: 'add', url: url, name: name }).then(function (result) {
        if (!result.ok) {
          showStatus('ext-repo-status', errorText(result, 'Repo sync failed.'), 'error');
          return;
        }
        $('ext-repo-url').value = '';
        $('ext-repo-name').value = '';
        showStatus('ext-repo-status', 'Synced repository.', 'ok');
        closeSimpleModal('ext-repo-modal');
        extApplyPayload(result);
      });
    });
  }

  function installExtZip() {
    var input = $('ext-zip-file');
    var file = input && input.files && input.files[0];
    if (!file) { showStatus('ext-zip-status', 'Choose a .zip or .ljext file first.', 'error'); return; }
    showStatus('ext-zip-status', 'Uploading bundle…');
    var reader = new FileReader();
    reader.onload = function () {
      request('POST', '/api/admin/extensions/install', {
        action: 'zip_base64',
        zip_base64: String(reader.result || ''),
        allowed_profile_ids: extSelectedInstallProfiles()
      }).then(function (result) {
        if (!result.ok) {
          showStatus('ext-zip-status', errorText(result, 'Upload failed.'), 'error');
          return;
        }
        input.value = '';
        showStatus('ext-zip-status', 'Extension installed.', 'ok');
        extApplyPayload(result);
      });
    };
    reader.readAsDataURL(file);
  }

  function installCustomFeed() {
    var name = ($('ext-feed-name').value || '').trim() || 'Custom M3U / JSON Feed';
    var url = ($('ext-feed-url').value || '').trim();
    if (!url) { showStatus('ext-feed-status', 'Enter an HTTPS feed URL.', 'error'); return; }
    var slug = name.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 40) || 'custom_feed';
    showStatus('ext-feed-status', 'Adding feed extension…');
    request('POST', '/api/admin/extensions/install', {
      action: 'custom_feed',
      ext_id: slug,
      name: name,
      feed_url: url,
      allowed_profile_ids: extSelectedInstallProfiles()
    }).then(function (result) {
      if (!result.ok) {
        showStatus('ext-feed-status', errorText(result, 'Failed to add feed.'), 'error');
        return;
      }
      $('ext-feed-url').value = '';
      showStatus('ext-feed-status', 'Added custom feed.', 'ok');
      closeSimpleModal('ext-feed-modal');
      extApplyPayload(result);
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
