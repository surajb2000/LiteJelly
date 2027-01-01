/* LiteJelly dedicated /user settings page — self-service account, theme, trackers, TV pairing */
(() => {
  'use strict';

  const DEFAULT_THEME = { surface: 'obsidian', seed: 'sky', custom: '' };
  const SEED_HEX = {
    sky: '#38bdf8',
    amber: '#f59e0b',
    rose: '#fb7185',
    emerald: '#34d399',
    violet: '#a78bfa',
    cobalt: '#60a5fa',
  };
  const VIEWER_KEY = 'litejelly.viewer';

  const state = {
    authRequired: false,
    authUser: null,
    profileId: null,
    theme: Object.assign({}, DEFAULT_THEME),
    traktTimer: null,
    traktDeviceCode: '',
    appEditProvider: '',
    trackerCaps: {},
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const el = {
    who: $('#who'),
    signOut: $('#sign-out'),
    sidebarAvatar: $('#user-sidebar-avatar'),
    sidebarName: $('#user-sidebar-name'),
    sidebarSub: $('#user-sidebar-sub'),
    gate: $('#gate'),
    main: $('#main'),
    accountNoLoginNote: $('#account-nologin-note'),
    accountSignedInWrap: $('#account-signedin-wrap'),
    accountMeta: $('#account-meta'),
    profileForm: $('#profile-form'),
    displayName: $('#display-name'),
    profileStatus: $('#profile-status'),
    passwordForm: $('#password-form'),
    currentPassword: $('#current-password'),
    newPassword: $('#new-password'),
    confirmPassword: $('#confirm-password'),
    passwordStatus: $('#password-status'),
    surfaceGroup: $('#surface-group'),
    seedGroup: $('#seed-group'),
    customColor: $('#custom-color'),
    themeReset: $('#theme-reset'),
    themeStatus: $('#theme-status'),
    trackerQueueNote: $('#tracker-queue-note'),
    trackerAccountsList: $('#tracker-accounts-list'),
    anilistTokenForm: $('#anilist-token-form'),
    anilistTokenHint: $('#anilist-token-hint'),
    anilistPinLink: $('#anilist-pin-link'),
    anilistNoClientHint: $('#anilist-no-client-hint'),
    anilistTokenField: $('#anilist-token-field'),
    anilistTokenSave: $('#anilist-token-save'),
    anilistTokenInput: $('#anilist-token-input'),
    anilistTokenCancel: $('#anilist-token-cancel'),
    trackerAppForm: $('#tracker-app-form'),
    trackerAppHeading: $('#tracker-app-heading'),
    trackerAppHint: $('#tracker-app-hint'),
    trackerCbWrap: $('#tracker-cb-wrap'),
    trackerAppCb: $('#tracker-app-cb'),
    trackerAppCopyCb: $('#tracker-app-copy-cb'),
    trackerAppId: $('#tracker-app-id'),
    trackerAppSecretWrap: $('#tracker-app-secret-wrap'),
    trackerAppSecret: $('#tracker-app-secret'),
    trackerAppClear: $('#tracker-app-clear'),
    trackerAppCancel: $('#tracker-app-cancel'),
    traktDeviceBox: $('#trakt-device-box'),
    traktDeviceQr: $('#trakt-device-qr'),
    traktDeviceCode: $('#trakt-device-code'),
    traktDeviceStatus: $('#trakt-device-status'),
    traktDeviceCancel: $('#trakt-device-cancel'),
    devicesCard: $('#devices'),
    navDevices: $('#nav-devices'),
    qcApproveForm: $('#qc-approve-form'),
    qcApproveCode: $('#qc-approve-code'),
    qcApproveBtn: $('#qc-approve-btn'),
    qcApproveStatus: $('#qc-approve-status'),
    statHours: $('#stat-hours'),
    statCompleted: $('#stat-completed'),
    statStreak: $('#stat-streak'),
    statBooks: $('#stat-books'),
    statPages: $('#stat-pages'),
    statPlaylists: $('#stat-playlists'),
    statSongs: $('#stat-songs'),
    activityList: $('#user-activity-list'),
    activityEmpty: $('#user-activity-empty'),
  };

  function setStatus(node, text, isErr) {
    if (!node) return;
    node.textContent = text || '';
    node.classList.toggle('is-error', !!isErr);
  }

  async function apiGet(url) {
    const resp = await fetch(url, { credentials: 'same-origin' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || ('Request failed (' + resp.status + ')'));
    return data;
  }

  function apiPost(url, payload) {
    return window.LiteJelly.shell.apiPost(url, payload);
  }

  function withProfileQuery(url) {
    if (state.authUser || !state.profileId) return url;
    const sep = url.indexOf('?') === -1 ? '?' : '&';
    return url + sep + 'profile=' + encodeURIComponent(String(state.profileId));
  }

  function withProfileBody(payload) {
    const out = Object.assign({}, payload || {});
    if (!state.authUser && state.profileId) out.profile = state.profileId;
    return out;
  }

  function parseHexRgb(hex) {
    return window.LiteJelly && window.LiteJelly.shell
      ? window.LiteJelly.shell.parseHexRgb(hex)
      : null;
  }

  function themeStorageKey() {
    if (state.profileId) return 'litejelly.theme.p.' + state.profileId;
    return 'litejelly.theme.anon';
  }

  function applyTheme(themeObj, persistMode) {
    const next = {
      surface: ['obsidian', 'oled', 'slate', 'daylight'].includes(themeObj && themeObj.surface)
        ? themeObj.surface
        : 'obsidian',
      seed: themeObj && themeObj.seed === 'custom'
        ? 'custom'
        : ((themeObj && SEED_HEX[themeObj.seed]) ? themeObj.seed : 'sky'),
      custom: (themeObj && themeObj.custom) ? String(themeObj.custom).trim() : '',
    };
    state.theme = next;

    const accentHex = (next.seed === 'custom' && parseHexRgb(next.custom))
      ? next.custom
      : (SEED_HEX[next.seed] || SEED_HEX.sky);

    if (window.LiteJelly && window.LiteJelly.shell) {
      window.LiteJelly.shell.applyTheme(next, false);
    }

    syncThemeControls(next, accentHex);

    if (persistMode) {
      try {
        window.localStorage.setItem(themeStorageKey(), JSON.stringify(next));
      } catch (err) { /* ignore storage failure */ }
    }
    if (persistMode === true) {
      saveThemePreference(next);
    }
  }

  function syncThemeControls(theme, accentHex) {
    if (el.surfaceGroup) {
      $$('button[data-surface]', el.surfaceGroup).forEach(btn => {
        const active = btn.dataset.surface === theme.surface;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-checked', active ? 'true' : 'false');
      });
    }
    if (el.seedGroup) {
      $$('button[data-seed]', el.seedGroup).forEach(btn => {
        const active = btn.dataset.seed === theme.seed;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-checked', active ? 'true' : 'false');
      });
    }
    if (el.customColor) {
      el.customColor.value = accentHex || SEED_HEX.sky;
    }
  }

  async function saveThemePreference(theme) {
    setStatus(el.themeStatus, 'Saving...', false);
    try {
      const { ok, data } = await apiPost('/api/auth/preferences', withProfileBody({ theme }));
      if (!ok || !data.ok) throw new Error(data.error || 'Could not save theme');
      setStatus(el.themeStatus, 'Saved', false);
    } catch (err) {
      setStatus(el.themeStatus, (err && err.message) || 'Could not save theme', true);
    }
  }

  function renderQrSvg(host, svgText) {
    if (!host) return;
    host.replaceChildren();
    if (!svgText || !window.DOMParser) return;
    try {
      const doc = new window.DOMParser().parseFromString(svgText, 'image/svg+xml');
      const svg = doc && doc.documentElement;
      if (svg && svg.nodeName.toLowerCase() === 'svg') {
        host.appendChild(document.importNode(svg, true));
      }
    } catch (err) { /* ignore malformed SVG */ }
  }

  function stopTraktDevicePoll() {
    if (state.traktTimer) {
      clearTimeout(state.traktTimer);
      state.traktTimer = null;
    }
    state.traktDeviceCode = '';
    if (el.traktDeviceBox) el.traktDeviceBox.hidden = true;
  }

  async function pollTraktDevice(intervalSec) {
    if (!state.traktDeviceCode) return;
    try {
      const { data } = await apiPost(
        '/api/trackers/poll',
        withProfileBody({ provider: 'trakt', device_code: state.traktDeviceCode }),
      );
      if (data && data.status === 'authorized') {
        stopTraktDevicePoll();
        await Promise.all([loadTrackers(), loadStats()]);
        return;
      }
      if (data && data.status === 'expired') {
        stopTraktDevicePoll();
        setStatus(el.trackerQueueNote, 'Trakt device code expired. Try again.', true);
        return;
      }
      const nextMs = ((data && data.status === 'slow_down') ? intervalSec + 3 : intervalSec) * 1000;
      state.traktTimer = setTimeout(() => pollTraktDevice(intervalSec), nextMs);
    } catch (err) {
      state.traktTimer = setTimeout(() => pollTraktDevice(intervalSec), intervalSec * 1000);
    }
  }

  async function startTraktDeviceFlow() {
    stopTraktDevicePoll();
    const { ok, data } = await apiPost('/api/trackers/connect', withProfileBody({ provider: 'trakt', action: 'start_device' }));
    if (!ok || !data.device_code) {
      setStatus(el.trackerQueueNote, (data && data.error) || 'Could not start Trakt sign-in', true);
      return;
    }
    state.traktDeviceCode = data.device_code;
    if (el.traktDeviceCode) el.traktDeviceCode.textContent = data.user_code || '';
    if (el.traktDeviceStatus) {
      el.traktDeviceStatus.textContent = 'Enter code at ' + (data.verification_url || 'trakt.tv/activate');
    }
    renderQrSvg(el.traktDeviceQr, data.qr_svg || '');
    if (el.traktDeviceBox) el.traktDeviceBox.hidden = false;
    state.traktTimer = setTimeout(() => pollTraktDevice(data.interval || 5), (data.interval || 5) * 1000);
  }

  async function startTrackerOAuth(provider) {
    const { ok, data } = await apiPost('/api/trackers/connect', withProfileBody({ provider, action: 'oauth' }));
    if (!ok) {
      setStatus(el.trackerQueueNote, (data && data.error) || 'Could not start tracker sign-in', true);
      return;
    }
    if (data && data.auth_url) {
      window.open(data.auth_url, 'litejelly_tracker_auth', 'width=540,height=720');
    }
  }

  function openTrackerAppForm(provider) {
    if (!el.trackerAppForm) return;
    const cap = (state.trackerCaps && state.trackerCaps[provider]) || {};
    const labels = {
      anilist: 'AniList OAuth API credentials',
      mal: 'MyAnimeList API credentials',
      trakt: 'Trakt.tv API credentials',
    };
    state.appEditProvider = provider;
    if (el.trackerAppHeading) el.trackerAppHeading.textContent = labels[provider] || 'API credentials';
    const cbUrl = window.location.origin + '/api/trackers/callback?provider=' + provider;
    if (el.trackerAppHint) {
      el.trackerAppHint.replaceChildren();
      const addLink = (href, text) => {
        const a = document.createElement('a');
        a.href = href;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.textContent = text;
        return a;
      };
      if (provider === 'trakt') {
        el.trackerAppHint.append(
          '1. Open ',
          addLink('https://trakt.tv/oauth/applications', 'trakt.tv/oauth/applications'),
          ' and create an app (redirect URI is optional for TV/device sign-in). 2. Paste its Client ID & Client Secret below.'
        );
      } else if (provider === 'anilist') {
        el.trackerAppHint.append(
          '1. Open ',
          addLink('https://anilist.co/settings/developer', 'anilist.co/settings/developer'),
          ' and set redirect URI to https://anilist.co/api/v2/oauth/pin (no LAN IP needed) or the URL below for popup OAuth.'
        );
      } else {
        el.trackerAppHint.append(
          '1. Open ',
          addLink('https://myanimelist.net/apiconfig', 'myanimelist.net/apiconfig'),
          ' and create an app with the App Redirect URL below. Keep it in sync if your LAN IP changes (prefer litejelly.local).'
        );
      }
    }
    if (el.trackerCbWrap) el.trackerCbWrap.hidden = (provider === 'trakt');
    if (el.trackerAppCb) el.trackerAppCb.textContent = cbUrl;
    if (el.trackerAppCopyCb) el.trackerAppCopyCb.textContent = 'Copy';
    if (el.trackerAppSecretWrap) el.trackerAppSecretWrap.hidden = (provider === 'mal');
    if (el.trackerAppId) el.trackerAppId.value = cap.custom_client_id || '';
    if (el.trackerAppSecret) {
      el.trackerAppSecret.value = '';
      el.trackerAppSecret.required = (provider === 'trakt' && !cap.has_custom_secret);
    }
    if (el.trackerAppClear) el.trackerAppClear.hidden = !cap.has_custom_app;
    if (el.anilistTokenForm) el.anilistTokenForm.hidden = true;
    el.trackerAppForm.hidden = false;
    if (el.trackerAppId) el.trackerAppId.focus();
  }

  function renderTrackerAccounts(data) {
    if (!el.trackerAccountsList) return;
    const byProv = {};
    ((data && data.accounts) || []).forEach(a => { byProv[a.provider] = a; });
    const caps = (data && data.capabilities) || {};
    state.trackerCaps = caps;
    if (el.trackerQueueNote) {
      const q = (data && data.queue_count) || 0;
      const pct = (data && data.scrobble_percent) || 85;
      el.trackerQueueNote.textContent =
        'Auto-scrobbles automatically after ' + pct + '% completion' + (q ? ' \u2022 ' + q + ' queued' : '.');
    }

    const defs = [
      { id: 'anilist', label: 'AniList', sub: 'Anime watch-progress' },
      { id: 'mal', label: 'MyAnimeList', sub: 'Anime watch-progress' },
      { id: 'trakt', label: 'Trakt.tv', sub: 'Films & shows watch-progress' },
    ];
    const frag = document.createDocumentFragment();
    defs.forEach(def => {
      const acc = byProv[def.id];
      const cap = caps[def.id] || {};
      const keySource = cap.has_custom_app
        ? 'Your API key'
        : (cap.has_server_default
          ? 'Server default API'
          : (def.id === 'anilist' ? 'Not connected' : 'Needs API key'));
      const row = document.createElement('div');
      row.className = 'tracker-row';

      const info = document.createElement('div');
      info.className = 'tracker-row-info';
      const name = document.createElement('div');
      name.className = 'tracker-row-name';
      name.textContent = def.label;
      const meta = document.createElement('div');
      meta.className = 'tracker-row-meta';
      if (acc && acc.has_token) {
        meta.textContent = 'Connected as ' + (acc.external_username || 'user')
          + (acc.enabled ? '' : ' (Paused)')
          + (def.id !== 'anilist' || cap.has_custom_app ? ' \u2022 ' + keySource : '');
      } else if (acc && acc.meta && acc.meta.last_error) {
        meta.textContent = 'Needs reconnect: ' + acc.meta.last_error;
      } else {
        meta.textContent = def.sub + ' \u2022 ' + keySource;
      }
      info.append(name, meta);

      const actions = document.createElement('div');
      actions.className = 'tracker-row-actions';
      const addBtn = (text, primary, fn) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'btn' + (primary ? ' primary' : '');
        b.textContent = text;
        b.addEventListener('click', fn);
        actions.appendChild(b);
      };

      if (acc && acc.has_token) {
        addBtn(acc.enabled ? 'Pause' : 'Resume', false, async () => {
          await apiPost('/api/trackers/connect', withProfileBody({ provider: def.id, action: 'toggle', enabled: !acc.enabled }));
          await Promise.all([loadTrackers(), loadStats()]);
        });
        addBtn('Disconnect', false, async () => {
          await apiPost('/api/trackers/disconnect', withProfileBody({ provider: def.id }));
          await Promise.all([loadTrackers(), loadStats()]);
        });
      } else if (def.id === 'anilist') {
        addBtn('Connect', true, () => {
          if (el.trackerAppForm) el.trackerAppForm.hidden = true;
          const ready = Boolean(cap.pin_url);
          if (el.anilistPinLink) el.anilistPinLink.href = cap.pin_url || '#';
          if (el.anilistTokenHint) el.anilistTokenHint.hidden = !ready;
          if (el.anilistNoClientHint) el.anilistNoClientHint.hidden = ready;
          if (el.anilistTokenField) el.anilistTokenField.hidden = !ready;
          if (el.anilistTokenSave) el.anilistTokenSave.hidden = !ready;
          if (el.anilistTokenForm) {
            el.anilistTokenForm.hidden = false;
            if (ready && el.anilistTokenInput) el.anilistTokenInput.focus();
          }
        });
      } else if (def.id === 'mal') {
        if (cap.oauth) addBtn('Connect', true, () => startTrackerOAuth('mal'));
      } else if (def.id === 'trakt') {
        if (cap.device) addBtn('Connect TV / Web', true, startTraktDeviceFlow);
      }
      if (def.id !== 'anilist') {
        addBtn(cap.has_custom_app ? 'Edit API key' : 'API key', !cap.oauth && !cap.device, () => openTrackerAppForm(def.id));
      }

      row.append(info, actions);
      frag.appendChild(row);
    });
    el.trackerAccountsList.replaceChildren(frag);
  }

  async function loadTrackers() {
    try {
      const data = await apiGet(withProfileQuery('/api/trackers'));
      renderTrackerAccounts(data);
    } catch (err) {
      if (el.trackerQueueNote) el.trackerQueueNote.textContent = 'Could not load tracker accounts.';
    }
  }

  function applySessionHeader(user) {
    if (user) {
      const label = user.display_name || user.username || 'Account';
      const roleLabel = user.role === 'admin' ? 'Admin' : 'Member';
      if (el.who) {
        el.who.textContent = label + ' (@' + user.username + ')';
        el.who.hidden = false;
      }
      if (el.sidebarAvatar) el.sidebarAvatar.textContent = label.charAt(0).toUpperCase();
      if (el.sidebarName) el.sidebarName.textContent = label;
      if (el.sidebarSub) el.sidebarSub.textContent = '@' + user.username + ' \u2022 ' + roleLabel;
      if (el.signOut) el.signOut.hidden = false;
      if (el.displayName) el.displayName.value = label;
      if (el.accountMeta) {
        el.accountMeta.textContent = 'Username @' + user.username + ' \u2022 ' + roleLabel;
      }
    } else {
      if (el.who) el.who.hidden = true;
      if (el.signOut) el.signOut.hidden = true;
      if (el.sidebarAvatar) el.sidebarAvatar.textContent = 'L';
      if (el.sidebarName) el.sidebarName.textContent = 'Local viewer';
      if (el.sidebarSub) el.sidebarSub.textContent = 'Profile #' + (state.profileId || 1) + ' \u2022 No-login mode';
    }
  }

  function formatRelativeDate(epochSec) {
    if (!epochSec) return '';
    const diff = Math.max(0, Math.floor(Date.now() / 1000 - epochSec));
    if (diff < 60) return 'Just now';
    if (diff < 3600) return Math.floor(diff / 60) + 'm ago';
    if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
    if (diff < 604800) return Math.floor(diff / 86400) + 'd ago';
    return new Date(epochSec * 1000).toLocaleDateString();
  }

  async function loadStats() {
    if (!el.statHours || !el.activityList) return;
    try {
      const data = await apiGet(withProfileQuery('/api/user/stats'));
      const s = (data && data.summary) || {};
      el.statHours.textContent = String(s.hours_watched || 0);
      el.statCompleted.textContent = String(s.completed_videos || 0);
      el.statStreak.textContent = s.streak_days > 0 ? (s.streak_days + '-day streak') : '';
      el.statBooks.textContent = String(s.books_finished || 0);
      el.statPages.textContent = s.pages_read > 0 ? (s.pages_read + ' pages') : (s.books_reading > 0 ? (s.books_reading + ' reading') : '');
      el.statPlaylists.textContent = String(s.playlists || 0);
      el.statSongs.textContent = s.songs_total > 0 ? (s.songs_total + ' songs') : '';

      const items = (data && Array.isArray(data.recent)) ? data.recent : [];
      el.activityList.replaceChildren();
      if (el.activityEmpty) el.activityEmpty.hidden = items.length > 0;
      items.forEach(item => {
        const li = document.createElement('li');
        li.className = 'user-activity-row';
        const info = document.createElement('div');
        info.className = 'user-activity-info';
        const title = document.createElement('span');
        title.className = 'user-activity-title';
        title.textContent = item.title || '';
        const meta = document.createElement('span');
        meta.className = 'user-activity-meta';
        const parts = [];
        if (item.subtitle) parts.push(item.subtitle);
        const rel = formatRelativeDate(item.updated_at);
        if (rel) parts.push(rel);
        meta.textContent = parts.join(' \u00b7 ');
        info.appendChild(title);
        info.appendChild(meta);
        const badge = document.createElement('span');
        badge.className = 'user-activity-badge' + (item.finished ? ' is-done' : '');
        badge.textContent = item.status || '';
        li.appendChild(info);
        li.appendChild(badge);
        el.activityList.appendChild(li);
      });
    } catch (err) {
      if (el.activityEmpty) el.activityEmpty.hidden = false;
    }
  }

  async function init() {
    const params = new URLSearchParams(window.location.search);
    const pairCode = (params.get('pair') || '').trim().toUpperCase();
    if (pairCode && el.qcApproveCode) {
      el.qcApproveCode.value = pairCode;
    }

    let session = null;
    try {
      session = await apiGet('/api/auth/session');
    } catch (err) {
      if (el.gate) el.gate.hidden = false;
      return;
    }

    state.authRequired = !!session.auth_required;
    if (session.authenticated && session.user) {
      state.authUser = session.user;
      state.profileId = session.user.profile_id || 1;
      if (el.gate) el.gate.hidden = true;
      if (el.main) el.main.hidden = false;
      if (el.accountNoLoginNote) el.accountNoLoginNote.hidden = true;
      if (el.accountSignedInWrap) el.accountSignedInWrap.hidden = false;
      if (el.devicesCard) el.devicesCard.hidden = false;
      if (el.navDevices) el.navDevices.hidden = false;
      applySessionHeader(session.user);
      const prefs = session.preferences || {};
      applyTheme(prefs.theme || DEFAULT_THEME, 'local');
    } else if (!session.auth_required) {
      // No-Login Mode: allow managing local profile theme & trackers cleanly.
      state.authUser = null;
      let localProfileId = 1;
      try {
        const saved = window.localStorage.getItem(VIEWER_KEY);
        if (saved && /^\d+$/.test(saved)) localProfileId = parseInt(saved, 10);
      } catch (err) { /* default to 1 */ }
      state.profileId = localProfileId;
      if (el.gate) el.gate.hidden = true;
      if (el.main) el.main.hidden = false;
      if (el.accountNoLoginNote) el.accountNoLoginNote.hidden = false;
      if (el.accountSignedInWrap) el.accountSignedInWrap.hidden = true;
      if (el.devicesCard) el.devicesCard.hidden = true;
      if (el.navDevices) el.navDevices.hidden = true;
      applySessionHeader(null);
      try {
        const prefsData = await apiGet('/api/auth/preferences?profile=' + encodeURIComponent(String(localProfileId)));
        const prefs = (prefsData && prefsData.preferences) || {};
        applyTheme(prefs.theme || DEFAULT_THEME, 'local');
      } catch (err) {
        applyTheme(DEFAULT_THEME, false);
      }
    } else {
      if (el.gate) el.gate.hidden = false;
      if (el.main) el.main.hidden = true;
      return;
    }

    await Promise.all([loadTrackers(), loadStats()]);

    if (pairCode && el.qcApproveCode && !el.devicesCard.hidden) {
      el.devicesCard.scrollIntoView({ behavior: 'smooth', block: 'center' });
      el.qcApproveCode.focus();
    }
  }

  // --- Event wiring ---
  if (el.signOut) {
    el.signOut.addEventListener('click', async () => {
      await apiPost('/api/auth/logout', {});
      window.location.href = '/';
    });
  }

  if (el.profileForm) {
    el.profileForm.addEventListener('submit', async event => {
      event.preventDefault();
      const name = el.displayName ? el.displayName.value.trim() : '';
      if (!name) return;
      setStatus(el.profileStatus, 'Saving...', false);
      try {
        const { ok, data } = await apiPost('/api/auth/profile', { display_name: name });
        if (!ok || !data.ok) {
          setStatus(el.profileStatus, data.error || 'Could not update name', true);
          return;
        }
        state.authUser = data.user;
        applySessionHeader(data.user);
        setStatus(el.profileStatus, 'Saved', false);
      } catch (err) {
        setStatus(el.profileStatus, 'Could not reach server', true);
      }
    });
  }

  if (el.passwordForm) {
    el.passwordForm.addEventListener('submit', async event => {
      event.preventDefault();
      const current = el.currentPassword ? el.currentPassword.value : '';
      const nextPw = el.newPassword ? el.newPassword.value : '';
      const confirm = el.confirmPassword ? el.confirmPassword.value : '';
      if (nextPw !== confirm) {
        setStatus(el.passwordStatus, 'New passwords do not match.', true);
        return;
      }
      setStatus(el.passwordStatus, 'Updating...', false);
      try {
        const { ok, data } = await apiPost('/api/auth/password', {
          current_password: current,
          new_password: nextPw,
        });
        if (!ok || !data.ok) {
          setStatus(el.passwordStatus, data.error || 'Could not update password', true);
          return;
        }
        el.passwordForm.reset();
        setStatus(el.passwordStatus, 'Password updated', false);
      } catch (err) {
        setStatus(el.passwordStatus, 'Could not reach server', true);
      }
    });
  }

  if (el.surfaceGroup) {
    el.surfaceGroup.addEventListener('click', event => {
      const btn = event.target.closest('button[data-surface]');
      if (!btn) return;
      applyTheme({ surface: btn.dataset.surface, seed: state.theme.seed, custom: state.theme.custom }, true);
    });
  }

  if (el.seedGroup) {
    el.seedGroup.addEventListener('click', event => {
      const btn = event.target.closest('button[data-seed]');
      if (!btn) return;
      applyTheme({ surface: state.theme.surface, seed: btn.dataset.seed, custom: '' }, true);
    });
  }

  if (el.customColor) {
    let colorTimer = null;
    el.customColor.addEventListener('input', () => {
      const next = { surface: state.theme.surface, seed: 'custom', custom: el.customColor.value };
      applyTheme(next, 'local');
      if (colorTimer) clearTimeout(colorTimer);
      colorTimer = setTimeout(() => {
        colorTimer = null;
        applyTheme(next, true);
      }, 300);
    });
    el.customColor.addEventListener('change', () => {
      if (colorTimer) {
        clearTimeout(colorTimer);
        colorTimer = null;
      }
      applyTheme({ surface: state.theme.surface, seed: 'custom', custom: el.customColor.value }, true);
    });
  }

  if (el.themeReset) {
    el.themeReset.addEventListener('click', () => applyTheme(DEFAULT_THEME, true));
  }

  if (el.anilistTokenForm) {
    el.anilistTokenForm.addEventListener('submit', async event => {
      event.preventDefault();
      const tok = el.anilistTokenInput ? el.anilistTokenInput.value.trim() : '';
      if (!tok) return;
      const { ok, data } = await apiPost('/api/trackers/connect', withProfileBody({
        provider: 'anilist',
        action: 'token',
        token: tok,
      }));
      if (ok) {
        if (el.anilistTokenInput) el.anilistTokenInput.value = '';
        el.anilistTokenForm.hidden = true;
        await Promise.all([loadTrackers(), loadStats()]);
      } else {
        setStatus(el.trackerQueueNote, (data && data.error) || 'Failed to save AniList token', true);
      }
    });
  }

  if (el.anilistTokenCancel) {
    el.anilistTokenCancel.addEventListener('click', () => {
      if (el.anilistTokenForm) el.anilistTokenForm.hidden = true;
    });
  }

  if (el.trackerAppCopyCb) {
    el.trackerAppCopyCb.addEventListener('click', () => {
      const txt = el.trackerAppCb ? el.trackerAppCb.textContent.trim() : '';
      if (!txt) return;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(txt).then(() => {
          el.trackerAppCopyCb.textContent = 'Copied!';
          setTimeout(() => { el.trackerAppCopyCb.textContent = 'Copy'; }, 1600);
        }).catch(() => {});
      }
    });
  }

  if (el.trackerAppForm) {
    el.trackerAppForm.addEventListener('submit', async event => {
      event.preventDefault();
      const prov = state.appEditProvider;
      if (!prov) return;
      const cid = el.trackerAppId ? el.trackerAppId.value.trim() : '';
      const csec = (prov !== 'mal' && el.trackerAppSecret) ? el.trackerAppSecret.value.trim() : '';
      if (!cid) {
        setStatus(el.trackerQueueNote, 'Client ID is required', true);
        return;
      }
      const { ok, data } = await apiPost('/api/trackers/connect', withProfileBody({
        provider: prov,
        action: 'save_app',
        client_id: cid,
        client_secret: csec,
      }));
      if (ok) {
        if (el.trackerAppSecret) el.trackerAppSecret.value = '';
        el.trackerAppForm.hidden = true;
        await Promise.all([loadTrackers(), loadStats()]);
        setStatus(el.trackerQueueNote, 'Saved API credentials. Click Connect to sign in.', false);
      } else {
        setStatus(el.trackerQueueNote, (data && data.error) || 'Failed to save API credentials', true);
      }
    });
  }

  if (el.trackerAppClear) {
    el.trackerAppClear.addEventListener('click', async () => {
      const prov = state.appEditProvider;
      if (!prov) return;
      const { ok, data } = await apiPost('/api/trackers/connect', withProfileBody({
        provider: prov,
        action: 'save_app',
        clear: true,
      }));
      if (ok) {
        if (el.trackerAppId) el.trackerAppId.value = '';
        if (el.trackerAppSecret) el.trackerAppSecret.value = '';
        el.trackerAppForm.hidden = true;
        await Promise.all([loadTrackers(), loadStats()]);
      } else {
        setStatus(el.trackerQueueNote, (data && data.error) || 'Failed to remove API key', true);
      }
    });
  }

  if (el.trackerAppCancel) {
    el.trackerAppCancel.addEventListener('click', () => {
      if (el.trackerAppForm) el.trackerAppForm.hidden = true;
    });
  }

  if (el.traktDeviceCancel) {
    el.traktDeviceCancel.addEventListener('click', stopTraktDevicePoll);
  }

  window.addEventListener('message', event => {
    if (event.origin === window.location.origin && event.data && event.data.type === 'litejelly-tracker-auth') {
      loadTrackers();
    }
  });

  if (el.qcApproveForm) {
    el.qcApproveForm.addEventListener('submit', async event => {
      event.preventDefault();
      if (!el.qcApproveCode) return;
      const code = el.qcApproveCode.value.trim().toUpperCase();
      if (!code) return;
      if (el.qcApproveBtn) el.qcApproveBtn.disabled = true;
      setStatus(el.qcApproveStatus, 'Linking...', false);
      try {
        const { ok, data } = await apiPost('/api/auth/quick-connect/approve', { code });
        if (!ok || !data.ok) {
          setStatus(el.qcApproveStatus, data.error || 'Code expired or not found', true);
          return;
        }
        el.qcApproveCode.value = '';
        setStatus(el.qcApproveStatus, 'TV linked.', false);
      } catch (err) {
        setStatus(el.qcApproveStatus, 'Could not reach server', true);
      } finally {
        if (el.qcApproveBtn) el.qcApproveBtn.disabled = false;
      }
    });
  }

  init();
})();
