/* LiteJelly web client.
 *
 * Card markup is cloned from a <template> and filled with textContent, so a
 * filename can never be interpreted as HTML.
 */
(function () {
 'use strict';

   /* Which kind of screen is this, judged by capability rather than identity.
   *
   * No browser reports "I am a television", and user-agent strings lie, so
   * the question asked here is the one that actually changes the design:
   * can the thing hover, and how big is it. A wide screen that cannot hover
   * is being driven by a remote from across a room.
   */
 const PROFILE_KEY = 'litejelly.profile';
 const PROFILES = ['tv', 'desktop', 'phone'];

 function mediaMatch(query) {
   return !!(window.matchMedia && window.matchMedia(query).matches);
  }

 function detectProfile() {
   if (Math.min(window.innerWidth, window.innerHeight) < 560
    || window.innerWidth < 900) {
   return 'phone';
  }
   // hover is Chrome 38+, pointer 41+, so both are safe on the TV floor.
   if (mediaMatch('(hover: none)') || mediaMatch('(pointer: coarse)')
    || mediaMatch('(pointer: none)')) {
   return 'tv';
  }
   if (!window.matchMedia) return 'desktop';
   return 'desktop';
  }

 function storedProfile() {
   try {
   const saved = window.localStorage.getItem(PROFILE_KEY);
   return PROFILES.indexOf(saved) === -1 ? '' : saved;
   } catch (err) {
   return '';
  }
  }

 function applyProfile(name, remember) {
   if (PROFILES.indexOf(name) === -1) return;
   state.profile = name;
   document.documentElement.setAttribute('data-profile', name);
   if (!remember) return;
   try {
   window.localStorage.setItem(PROFILE_KEY, name);
   } catch (err) {
   // Private mode; the profile just will not persist.
  }
  }

 // A remote that turns out to have a mouse should stop being treated as a
 // remote. Detection is a starting guess, not a verdict.
 function watchInputModality() {
   if (storedProfile()) return;
   function sawPointer() {
   if (state.profile === 'tv' && window.innerWidth >= 900) {
    applyProfile('desktop', false);
   }
   document.removeEventListener('mousemove', sawPointer, true);
  }
   document.addEventListener('mousemove', sawPointer, true);
  }

 const API = {
   config: '/api/config',
   events: '/api/events',
   library: '/api/library',
   rescan: '/api/rescan',
   playback: '/api/playback',
   playbackDiag: '/api/playback/diag',
   seekpoint: '/api/seekpoint',
   skip: '/api/skip',
   progress: '/api/progress',
   progressBulk: '/api/progress/bulk',
   thumbnail: '/api/thumbnail',
   trickplay: '/api/trickplay',
   artwork: '/api/artwork',
   image: '/api/image',
   series: '/api/series',
   details: '/api/details',
   subtitle: '/api/subtitle',
   subtitleList: '/api/subtitles',
   subtitleFonts: '/api/subtitle/fonts',
   subtitleUpload: '/api/subtitles/upload',
   subtitleSearch: '/api/subtitles/search',
   subtitleFetch: '/api/subtitles/fetch',
   librarySearch: '/api/library/search',
   libraryIdentify: '/api/library/identify',
   profiles: '/api/profiles',
   authSession: '/api/auth/session',
   authLogin: '/api/auth/login',
   authSwitch: '/api/auth/switch',
   authLogout: '/api/auth/logout',
   quickConnect: '/api/auth/quick-connect',
   quickConnectApprove: '/api/auth/quick-connect/approve',
   authPreferences: '/api/auth/preferences',
   extPreferences: '/api/extensions/preferences'
 };

 const SEEK_SMALL = 10;
 // Matches the server's MIN_RESUME_SECONDS: below this nothing was watched.
 const MIN_RESUME = 15;
 const VOLUME_STEP = 0.05;
 const SPEEDS = [0.75, 1, 1.25, 1.5, 2];
 const PROGRESS_SAVE_INTERVAL = 10000;
 const SEEK_COMMIT_DELAY = 300;
 const SEEK_BURST_WINDOW = 1200;
 const OSD_TIMEOUT = 3500;
 const PAUSED_IDLE_TIMEOUT = 15000;

 const state = {
   view: 'LIBRARY',
   profile: 'desktop',
   viewer: null,
   viewers: [],
   authRequired: false,
   authUser: null,
   accounts: [],
   hasUsers: true,
   hasAdmin: true,
   preferences: {},
   pendingPairCode: '',
   qcState: null,
   qcTimer: null,
   eventSource: null,
   videos: [],
   filtered: [],
   entries: [],
   progress: {},
   watch: 'all',
   genre: 'all',
   category: 'all',
   sort: 'recent',
   query: '',
   seriesId: null,
   seriesData: null,
   season: 'all',
   detailId: null,
   detailData: null,
   libraryScrollY: 0,
   heroVideoId: '',
   returnUrl: '',
   canPopPlayer: false,
   columns: 4,
   ffmpegAvailable: false,
   allowViewerIdentify: true,
   isAdmin: false,
   identifyTarget: null,
   identifyReturnFocus: null,
   identifyBusy: false,
   playback: null,
   offset: 0,
   restartAt: null,        // where an in-flight restart is aiming
   restartToken: 0,
   scrubbing: false,
   seekTimer: null,
   seekBurstDelta: 0,
   seekBurstTimer: null,
   pendingSeek: null,
   pendingForward: false,
   transport: 'direct',      // 'direct' | 'hls' | 'mse' | 'classic' for the current playback
   osdTimer: null,
   pausedIdleTimer: null,
   stallTimer: null,
   lastSave: 0,
   lastSavedPosition: -1,
   speedIndex: (function () {
     try {
       var idx = SPEEDS.indexOf(Number(localStorage.getItem('litejelly_speed')));
       return idx >= 0 ? idx : 1;
     } catch (err) { return 1; }
   })(),
   aspect: 'contain',
   wakeLock: null,
   subtitleTracks: [],
   audioTracks: [],
   audioTrack: -1,
   trackScope: '',
   trickplay: null,
   trickplayTimer: null,
   audioLevel: 'off',
   activeSubtitle: 'off',
   burnSubtitle: '',
   quality: 'auto',
   qualities: [],
   hlsLevels: [],
   hlsLevelIndex: -1,
   audioOffset: 0,
   appliedAudioOffset: 0,
   subtitleOffset: 0,
   timingStep: { subtitle: 10, audio: 50 },
   audioApplyTimer: null,
   subtitleTimer: null,
   subtitleSignature: null,
   lastCueKey: null,
   lastPointerMove: 0,
   autoplayBlocked: false,
   continueWatching: [],
   upNextTimer: null,
   skipSegment: null,
   skipTimer: null,
   dismissedSkipKey: '',
   skipRetry: null
 };

 const $ = (sel, root) => (root || document).querySelector(sel);
 const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

 const el = {};
 const playerSession = new window.LiteJellyPlayerSession();
 playerSession.bind(state, ['playback', 'offset', 'restartAt', 'restartToken', 'transport',
   'pendingSeek', 'pendingForward', 'scrubbing', 'seekTimer', 'osdTimer', 'stallTimer', 'subtitleTimer',
   'audioApplyTimer', 'trickplayTimer', 'upNextTimer', 'skipTimer', 'skipRetry', 'activeSubtitle',
   'quality', 'audioTrack', 'audioLevel', 'audioOffset', 'subtitleOffset', 'burnSubtitle']);
 let cardTemplate = null;
 let libraryView = null;
 let transport = null;
 let menus = null;
 let subtitles = null;
 let playerStats = null;

 // --- Utilities
 const ljShell = () => (window.LiteJelly && window.LiteJelly.shell) || null;
 function formatTime(seconds) {
   const sh = ljShell();
   if (sh) return sh.formatTime(seconds);
   return '0:00';
  }

 function formatDate(iso) {
   if (!iso) return '';
   const date = new Date(iso);
   if (isNaN(date.getTime())) return '';
   return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
  }

 function debounce(fn, wait) {
   let timer;
   return function () {
   const args = arguments;
   clearTimeout(timer);
   timer = setTimeout(() => fn.apply(null, args), wait);
   };
  }

 async function getJSON(url, signal) {
   const response = await fetch(url, {
   credentials: 'same-origin',
   headers: { Accept: 'application/json' },
   signal: signal
   });
   if (!response.ok) {
   let message = 'Request failed (' + response.status + ')';
   try {
    const body = await response.json();
    if (body && body.error) message = body.error;
   } catch (err) { /* fall back to the generic message */ }
   const err = new Error(message);
   err.status = response.status;
   throw err;
  }
   return response.json();
  }

 function postJSON(url, payload, signal) {
   return fetch(url, {
   method: 'POST',
   credentials: 'same-origin',
   signal: signal,
   headers: { 'Content-Type': 'application/json' },
   body: JSON.stringify(payload)
   });
  }

 async function postJSONData(url, payload, signal) {
   const resp = await postJSON(url, payload, signal);
   let data = {};
   try { data = await resp.json(); } catch (err) { data = {}; }
   return { ok: resp.ok, status: resp.status, data: data || {} };
  }

 function cancelRetry(timerKey) {
   if (state[timerKey]) clearTimeout(state[timerKey]);
   state[timerKey] = null;
  }

 function scheduleRetry(timerKey, delays, attempt, fn) {
   cancelRetry(timerKey);
   if (attempt >= delays.length) return;
   state[timerKey] = setTimeout(() => {
   state[timerKey] = null;
   fn();
   }, delays[attempt]);
  }

 function announce(message) {
   const live = el.srAnnouncer;
   if (!live || !message) return;
   const text = String(message);
   if (live.textContent === text) {
   live.textContent = '';
   requestAnimationFrame(() => { live.textContent = text; });
   } else {
   live.textContent = text;
  }
  }

 function syncToastMount() {
   const toast = el.toast;
   if (!toast) return;
   const host = fullscreenElement() || document.body;
   if (toast.parentNode !== host) host.appendChild(toast);
  }

 function showToast(message, duration) {
   const toast = el.toast;
   if (toast) {
   syncToastMount();
   toast.textContent = message;
   toast.classList.remove('hidden');
   clearTimeout(toast._timer);
   toast._timer = setTimeout(() => toast.classList.add('hidden'), duration || 2200);
  }
   announce(message);
  }

 function focusableWithin(container) {
   if (!container) return [];
   const nodes = container.querySelectorAll(
   'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), ' +
   'select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
   );
   const out = [];
   for (let i = 0; i < nodes.length; i++) {
   const node = nodes[i];
   if (node.offsetParent !== null && !node.closest('.hidden')) {
    out.push(node);
   }
  }
   return out;
  }

 function trapFocus(container, event) {
   if (event.key !== 'Tab' || !container) return false;
   const list = focusableWithin(container);
   if (!list.length) {
   event.preventDefault();
   return true;
  }
   const first = list[0];
   const last = list[list.length - 1];
   const active = document.activeElement;
   if (event.shiftKey) {
   if (active === first || !container.contains(active)) {
    event.preventDefault();
    last.focus();
   }
   } else if (active === last || !container.contains(active)) {
   event.preventDefault();
   first.focus();
  }
   return true;
  }

 function restoreElementFocus(target, fallback) {
   const chosen = (target && document.contains(target) && target.offsetParent !== null)
   ? target
   : ((fallback && document.contains(fallback) && fallback.offsetParent !== null) ? fallback : null);
   if (chosen) chosen.focus();
  }

 // --- URL routing
 let pendingRoute = null;

 function parseQueryParams(search) {
   const out = {};
   const raw = (search || '').replace(/^\?/, '');
   if (!raw) return out;
   raw.split('&').forEach(pair => {
   if (!pair) return;
   const eq = pair.indexOf('=');
   const k = eq === -1 ? pair : pair.slice(0, eq);
   const v = eq === -1 ? '' : pair.slice(eq + 1);
   try {
    const key = decodeURIComponent(k.replace(/\+/g, ' '));
    const val = decodeURIComponent(v.replace(/\+/g, ' '));
    if (key) out[key] = val;
   } catch (err) { /* ignore malformed escape sequences */ }
   });
   return out;
  }

 function parseRoute(search) {
   const params = parseQueryParams(search === undefined ? window.location.search : search);
   const categories = { all: 1, shows: 1, anime: 1, movies: 1, unrecognized: 1 };
   const filters = { all: 1, unwatched: 1, started: 1, watched: 1 };
   const sorts = { recent: 1, name: 1, size: 1, folder: 1 };
   return {
   category: categories[params.category] ? params.category : 'all',
   watch: filters[params.filter] ? params.filter : 'all',
   genre: params.genre || 'all',
   sort: sorts[params.sort] ? params.sort : 'recent',
   query: params.q || '',
   series: params.series || '',
   season: params.season || 'all',
   detail: params.film || '',
   watchId: params.watch || '',
   returnTo: (params.return && params.return.indexOf('/extensions') === 0) ? params.return : ''
   };
  }

 function currentRouteUrl() {
   const parts = [];
   function add(k, v) {
   parts.push(encodeURIComponent(k) + '=' + encodeURIComponent(v));
  }
   if (state.category && state.category !== 'all') add('category', state.category);
   if (state.watch && state.watch !== 'all') add('filter', state.watch);
   if (state.genre && state.genre !== 'all') add('genre', state.genre);
   if (state.sort && state.sort !== 'recent') add('sort', state.sort);
   if (state.query) add('q', state.query);
   if (state.seriesId) {
   add('series', state.seriesId);
   if (state.season && state.season !== 'all') add('season', state.season);
   } else if (state.detailId) {
   add('film', state.detailId);
  }
   if (state.view === 'PLAYER' && playerSession.videoId) {
   add('watch', playerSession.videoId);
  }
   return window.location.pathname + (parts.length ? '?' + parts.join('&') : '');
  }

 function withHistoryPushed(payload, pushed) {
   if (!payload || typeof payload !== 'object') return null;
   const copy = {};
   const keys = Object.keys(payload);
   for (let i = 0; i < keys.length; i++) copy[keys[i]] = payload[keys[i]];
   copy.pushed = !!pushed;
   return copy;
  }

 function syncUrl(mode, historyState) {
   if (!window.history || !history.replaceState) return;
   const target = currentRouteUrl();
   const current = window.location.pathname + window.location.search;
   const wasPushed = !!(history.state && history.state.pushed);
   const payload = historyState === undefined ? null : historyState;
   if (mode === 'push' && history.pushState) {
   if (target !== current) {
    history.pushState(withHistoryPushed(payload, true), '', target);
   } else {
    history.replaceState(withHistoryPushed(payload, wasPushed), '', target);
   }
   } else {
   history.replaceState(
    withHistoryPushed(payload, (payload && payload.pushed) || wasPushed),
    '',
    target
   );
  }
  }

 function applyBrowseRoute(route) {
   state.category = route.category;
   state.watch = route.watch;
   state.genre = route.genre;
   state.sort = route.sort;
   state.query = route.query;
   state.returnUrl = route.returnTo || '';
   if (el.searchInput) el.searchInput.value = state.query;
   if (el.sortSelect) el.sortSelect.value = state.sort;
   syncChipGroup(el.watchChips, 'watch');
  }

 // --- Fullscreen
 function fullscreenElement() {
   return document.fullscreenElement || document.webkitFullscreenElement ||
   document.mozFullScreenElement || document.msFullscreenElement || null;
  }

 function lockPhoneLandscape() {
   if (state.profile !== 'phone') return;
   if (screen.orientation && screen.orientation.lock) {
    screen.orientation.lock('landscape').catch(() => {});
   }
  }

 function syncPhoneOrientationOnFullscreen() {
   if (state.profile !== 'phone') return;
   if (fullscreenElement()) {
    if (state.view === 'PLAYER') lockPhoneLandscape();
   } else {
    releasePhoneLandscape();
   }
  }

 function toggleFullscreen() {
   if (!fullscreenElement()) {
   const target = state.view === 'PLAYER' ? el.player : document.documentElement;
   const request = target.requestFullscreen || target.webkitRequestFullscreen ||
    target.mozRequestFullScreen || target.msRequestFullscreen;
   if (!request) {
    showToast('Fullscreen is not supported on this device', 3000);
    return;
   }
   const result = request.call(target);
   if (result && result.then) {
    result.then(() => {
     if (state.view === 'PLAYER') lockPhoneLandscape();
    }).catch(() => showToast('Fullscreen blocked'));
   } else if (state.view === 'PLAYER') {
    lockPhoneLandscape();
   }
   } else {
   const exit = document.exitFullscreen || document.webkitExitFullscreen ||
    document.mozCancelFullScreen || document.msExitFullscreen;
   if (exit) {
    const result = exit.call(document);
    if (result && result.catch) result.catch(() => {});
   }
  }
  }

 function syncFullscreenIcons() {
   const isFull = !!fullscreenElement();
   const btn = $('#player-fs-btn');
   const enter = $('.fs-icon-enter');
   const exit = $('.fs-icon-exit');
   if (enter) enter.classList.toggle('hidden', isFull);
   if (exit) exit.classList.toggle('hidden', !isFull);
   if (btn) {
    btn.title = isFull ? 'Exit fullscreen' : 'Fullscreen';
    btn.setAttribute('aria-label', isFull ? 'Exit fullscreen' : 'Fullscreen');
    btn.setAttribute('aria-pressed', String(isFull));
   }
  }

 // --- Picture-in-Picture (lazy doc-pip.js for subtitles + browse mode)
 let docPipRequested = false;
 function ensureDocPip() {
   if (docPipRequested || (window.LiteJelly && window.LiteJelly.docPip)) return;
   docPipRequested = true;
   const s = document.createElement('script');
   s.src = '/static/doc-pip.js';
   document.head.appendChild(s);
  }

 function pipSupported() {
   const v = el.video;
   if (!v || v.disablePictureInPicture) return false;
   return !!(window.documentPictureInPicture && typeof window.documentPictureInPicture.requestWindow === 'function') ||
    (!!document.pictureInPictureEnabled && typeof v.requestPictureInPicture === 'function') ||
    typeof v.webkitSetPresentationMode === 'function';
  }

 function isPipActive() {
   const dp = window.LiteJelly && window.LiteJelly.docPip;
   if (dp && dp.isOpen()) return true;
   const v = el.video;
   if (!v) return false;
   return document.pictureInPictureElement === v ||
    (typeof v.webkitPresentationMode === 'string' && v.webkitPresentationMode === 'picture-in-picture');
  }

 function syncPipButton() {
   const active = isPipActive();
   document.body.classList.toggle('pip-active', active);
   if (active) {
    el.library.classList.remove('hidden');
    document.body.classList.remove('playing');
   } else if (state.view === 'PLAYER') {
    el.library.classList.add('hidden');
    document.body.classList.add('playing');
   }
   const btn = $('#player-pip-btn');
   if (!btn) return;
   const ok = pipSupported();
   btn.classList.toggle('hidden', !ok);
   if (!ok) return;
   btn.title = active ? 'Exit Picture-in-Picture (Shift+P)' : 'Picture-in-Picture (Shift+P)';
   btn.setAttribute('aria-label', active ? 'Exit Picture-in-Picture' : 'Picture-in-Picture');
   btn.setAttribute('aria-pressed', String(active));
  }

 function exitPip() {
   const dp = window.LiteJelly && window.LiteJelly.docPip;
   if (dp && dp.isOpen()) { dp.close(el.player); return; }
   const v = el.video;
   if (!isPipActive()) return;
   if (document.pictureInPictureElement === v && typeof document.exitPictureInPicture === 'function') {
    document.exitPictureInPicture().catch(() => {});
   } else if (v && typeof v.webkitSetPresentationMode === 'function') {
    try { v.webkitSetPresentationMode('inline'); } catch (_) {}
   }
  }

 function togglePip() {
   const v = el.video;
   if (!pipSupported()) { showToast('Picture-in-Picture is not supported on this device', 2600); return; }
   if (isPipActive()) { exitPip(); return; }
   if (!v || v.readyState === 0) { showToast('Start playback before opening Picture-in-Picture', 2200); return; }
   const dp = window.LiteJelly && window.LiteJelly.docPip;
   if (dp && window.documentPictureInPicture && typeof window.documentPictureInPicture.requestWindow === 'function') {
    dp.open({ video: v, player: el.player, subtitleLayer: el.subtitleLayer, subtitleStage: el.subtitleStage, onTogglePlay: togglePlayPause, onChange: syncPipButton })
     .catch(() => fallbackVideoPip(v));
    return;
   }
   fallbackVideoPip(v);
  }

 function fallbackVideoPip(v) {
   if (typeof v.requestPictureInPicture === 'function' && document.pictureInPictureEnabled) {
    v.requestPictureInPicture().catch(() => showToast('Picture-in-Picture unavailable'));
   } else if (typeof v.webkitSetPresentationMode === 'function') {
    try { v.webkitSetPresentationMode('picture-in-picture'); } catch (_) { showToast('Picture-in-Picture unavailable'); }
   }
  }

 // --- Screen wake lock
 async function acquireWakeLock() {
   if (!('wakeLock' in navigator) || state.wakeLock) return;
   if (!playerSession.active) return;
   const operation = playerSession.next('wake');
   try {
   const lock = await navigator.wakeLock.request('screen');
   if (!playerSession.current(operation)) { lock.release().catch(() => {}); return; }
   state.wakeLock = lock;
   state.wakeLock.addEventListener('release', () => { state.wakeLock = null; });
   } catch (err) { /* denied or unsupported */ }
  }

 function releaseWakeLock() {
   playerSession.cancel('wake');
   if (state.wakeLock) {
   state.wakeLock.release().catch(() => {});
   state.wakeLock = null;
  }
  }

 // --- Viewer profiles
 // "Viewer" because state.profile already names the device layout.
 const VIEWER_KEY = 'litejelly_viewer';

 function storedViewer() {
   try {
   return window.localStorage.getItem(VIEWER_KEY) || '';
   } catch (err) {
   return '';
  }
  }

 function forgetViewer() {
   state.viewer = null;
   try { window.localStorage.removeItem(VIEWER_KEY); } catch (err) { /* private mode */ }
  }

 function withViewer(url) {
   if (!state.viewer) return url;
   return url + (url.indexOf('?') === -1 ? '?' : '&') +
   'profile=' + encodeURIComponent(state.viewer.id);
  }

 function viewerPayload(payload) {
   if (state.viewer) payload.profile = state.viewer.id;
   return payload;
  }

 const DEFAULT_THEME = { surface: 'obsidian', seed: 'sky', custom: '' };
 const SEED_HEX = {
   sky: '#38bdf8',
   amber: '#f59e0b',
   rose: '#fb7185',
   emerald: '#34d399',
   violet: '#a78bfa',
   cobalt: '#60a5fa'
 };

 function parseHexRgb(hex) {
   const sh = ljShell();
   return sh ? sh.parseHexRgb(hex) : null;
  }

 function themeStorageKey() {
   if (state.authUser && state.authUser.profile_id != null) {
   return 'litejelly.theme.p.' + state.authUser.profile_id;
  }
   if (state.viewer && state.viewer.id != null) {
   return 'litejelly.theme.p.' + state.viewer.id;
  }
   return 'litejelly.theme.anon';
  }

 async function saveThemePreference(themeObj) {
   if (!state.authUser && !state.viewer) return;
   const payload = { theme: themeObj };
   if (!state.authUser && state.viewer && state.viewer.id != null) {
   payload.profile = state.viewer.id;
  }
   try {
   const resp = await postJSON(API.authPreferences, payload);
   if (!resp.ok) showToast('Could not save theme preference');
   } catch (err) {
   showToast('Could not save theme preference');
  }
  }

 async function loadProfilePreferences(profileId) {
   if (!profileId || state.authUser) return;
   try {
   const data = await getJSON(API.authPreferences + '?profile=' + encodeURIComponent(profileId));
   if (data && data.preferences) applyPreferences(data.preferences);
   } catch (err) { /* ignore on older servers */ }
  }

 function applyTheme(theme, persist) {
   const raw = (theme && typeof theme === 'object')
   ? theme
   : { surface: typeof theme === 'string' ? theme : 'obsidian', seed: 'sky', custom: '' };
   const surfaces = { obsidian: 1, oled: 1, slate: 1, daylight: 1 };
   const surface = surfaces[raw.surface] ? raw.surface : DEFAULT_THEME.surface;
   const seed = (raw.seed === 'custom' && parseHexRgb(raw.custom))
   ? 'custom'
   : (SEED_HEX[raw.seed] ? raw.seed : DEFAULT_THEME.seed);
   const custom = seed === 'custom' ? String(raw.custom) : '';
   const next = { surface: surface, seed: seed, custom: custom };
   state.theme = next;
   const sh = ljShell();
   if (sh) sh.applyTheme(next, false);
   syncThemeControls(next);
   if (!persist) return;
   try {
   window.localStorage.setItem(themeStorageKey(), JSON.stringify(next));
   } catch (err) { /* private mode */ }
   if (persist !== 'local') {
   state.preferences = state.preferences || {};
   state.preferences.theme = next;
   saveThemePreference(next);
  }
  }

 function loadStoredTheme() {
   try {
   const saved = window.localStorage.getItem(themeStorageKey());
   if (saved) return JSON.parse(saved);
   } catch (err) { /* ignore malformed JSON */ }
   return DEFAULT_THEME;
  }

 function themeWhoLabel() {
   return (state.authUser && (state.authUser.display_name || state.authUser.username))
    || (state.viewer && state.viewer.name) || '';
  }

 function syncThemeControls(theme) {
   if (el.menuThemeTag) {
   const surfNames = { obsidian: 'Obsidian', oled: 'OLED', slate: 'Slate', daylight: 'Daylight' };
   el.menuThemeTag.textContent = surfNames[theme.surface] || 'Obsidian';
  }
   if (window.LiteJelly && window.LiteJelly.themeStudio) {
   window.LiteJelly.themeStudio.sync(theme, themeWhoLabel());
  }
  }

 function themeModalOpen() {
   return !!el.themeModal && !el.themeModal.classList.contains('hidden');
  }

 let themeStudioPromise = null;
 function loadThemeStudio() {
   if (window.LiteJelly && window.LiteJelly.themeStudio) return Promise.resolve(window.LiteJelly.themeStudio);
   if (themeStudioPromise) return themeStudioPromise;
   if (!document.querySelector('link[href="/static/theme-studio.css"]')) {
   const link = document.createElement('link');
   link.rel = 'stylesheet';
   link.href = '/static/theme-studio.css';
   document.head.appendChild(link);
  }
   themeStudioPromise = new Promise((resolve, reject) => {
   const s = document.createElement('script');
   s.src = '/static/theme-studio.js';
   s.async = true;
   s.onload = () => resolve(window.LiteJelly && window.LiteJelly.themeStudio);
   s.onerror = reject;
   document.head.appendChild(s);
  }).catch(() => { themeStudioPromise = null; return null; });
   return themeStudioPromise;
  }

 function openThemeModal() {
   if (!el.themeModal) return;
   state.themeReturnFocus = document.activeElement !== document.body ? document.activeElement : el.accountBtn;
   loadThemeStudio().then(ts => {
   if (!ts || !el.themeModal) return;
   ts.open(el.themeModal, {
    getTheme: () => state.theme || DEFAULT_THEME,
    getWho: themeWhoLabel,
    applyTheme: applyTheme,
    onClose: closeThemeModal
   });
  });
  }

 function closeThemeModal() {
   if (!themeModalOpen()) return;
   el.themeModal.classList.add('hidden');
   const target = state.themeReturnFocus;
   state.themeReturnFocus = null;
   restoreElementFocus(target, el.accountBtn);
  }

 function applyPreferences(prefs) {
   state.preferences = prefs || {};
   if (state.preferences.theme) {
   applyTheme(state.preferences.theme, 'local');
   } else if (state.preferences.accent) {
   applyTheme({ surface: 'obsidian', seed: 'custom', custom: String(state.preferences.accent) }, 'local');
   } else {
   applyTheme(DEFAULT_THEME, false);
  }
  }

 function stopQuickConnect() {
   if (state.qcTimer) {
   clearTimeout(state.qcTimer);
   state.qcTimer = null;
  }
   state.qcState = null;
  }

 function renderQrInto(host, svgText) {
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

 function renderQrSvg(svgText) {
   renderQrInto(el.authQcQr, svgText);
  }

 async function refreshQuickConnect() {
   stopQuickConnect();
   const open = state.profile === 'tv' || (el.authQcBox && el.authQcBox.classList.contains('is-open'));
   if (!open) return;
   if (el.authQcStatus) el.authQcStatus.textContent = 'Generating code...';
   try {
   const resp = await postJSON(API.quickConnect, {});
   const data = await resp.json();
   if (!resp.ok || !data || !data.code) {
    if (el.authQcStatus) el.authQcStatus.textContent = 'Quick Connect unavailable';
    return;
   }
   state.qcState = { code: data.code, secret: data.secret };
   if (el.authQcCode) el.authQcCode.textContent = data.code;
   renderQrSvg(data.qr_svg || '');
   if (el.authQcStatus) el.authQcStatus.textContent = 'Scan QR or approve code on a signed-in device';
   pollQuickConnect();
   } catch (err) {
   if (el.authQcStatus) el.authQcStatus.textContent = 'Could not connect';
  }
  }

 function pollQuickConnect() {
   if (!state.qcState || !authGateOpen()) return;
   const current = state.qcState;
   state.qcTimer = setTimeout(async () => {
   if (!state.qcState || state.qcState.code !== current.code || !authGateOpen()) return;
   try {
    const url = API.quickConnect + '?code=' + encodeURIComponent(current.code) +
     '&secret=' + encodeURIComponent(current.secret);
    const data = await getJSON(url);
    if (data && data.status === 'approved' && data.user) {
     completeSignedIn(data.user, data.preferences || {}, data.accounts || []);
     return;
    }
    pollQuickConnect();
   } catch (err) {
    if (err && err.status === 404) {
     if (el.authQcStatus) el.authQcStatus.textContent = 'Code expired. Click New code.';
    } else {
     pollQuickConnect();
    }
   }
   }, 2500);
  }

 function authGateOpen() {
   return !!el.authGate && !el.authGate.classList.contains('hidden');
  }

 function tileAccentColor(acct) {
   const theme = acct && acct.theme;
   if (theme && theme.seed === 'custom' && parseHexRgb(theme.custom)) return theme.custom;
   if (theme && SEED_HEX[theme.seed]) return SEED_HEX[theme.seed];
   return '#38bdf8';
  }

 function renderAuthProfiles() {
   if (!el.authAccountGrid) return;
   el.authAccountGrid.replaceChildren();
   const list = Array.isArray(state.accounts) ? state.accounts : [];
   list.forEach(acct => {
   const tile = document.createElement('div');
   tile.className = 'auth-account-tile' + (acct.active ? ' is-active' : '');
   tile.setAttribute('role', 'listitem');

   const pick = document.createElement('button');
   pick.type = 'button';
   pick.className = 'auth-account-pick';
   const label = acct.display_name || acct.username || 'User';
   pick.setAttribute('aria-label', 'Switch to ' + label);

   const avatar = document.createElement('span');
   avatar.className = 'auth-tile-avatar';
   avatar.setAttribute('aria-hidden', 'true');
   const bg = tileAccentColor(acct);
   avatar.style.background = bg;
   const rgb = parseHexRgb(bg);
   if (rgb) {
    const luma = (0.299 * rgb.r + 0.587 * rgb.g + 0.114 * rgb.b) / 255;
    avatar.style.color = luma > 0.55 ? '#04121f' : '#ffffff';
   }
   avatar.textContent = label.slice(0, 1).toUpperCase();

   const name = document.createElement('span');
   name.className = 'auth-tile-name';
   name.textContent = label;

   const user = document.createElement('span');
   user.className = 'auth-tile-user';
   const roleLabel = acct.role === 'admin' ? 'Admin' : 'Member';
   user.textContent = '@' + acct.username + ' \u2022 ' + roleLabel;

   const badge = document.createElement('span');
   badge.className = 'auth-tile-badge';
   badge.textContent = acct.active ? 'Active session' : 'Signed in';

   pick.appendChild(avatar);
   pick.appendChild(name);
   pick.appendChild(user);
   pick.appendChild(badge);
   pick.addEventListener('click', () => switchAccount(acct.sid));

   const out = document.createElement('button');
   out.type = 'button';
   out.className = 'auth-tile-logout';
   out.textContent = 'Sign out';
   out.setAttribute('aria-label', 'Sign out ' + label);
   out.addEventListener('click', event => {
    event.stopPropagation();
    signOutAccount(acct.sid);
   });

   tile.appendChild(pick);
   tile.appendChild(out);
   el.authAccountGrid.appendChild(tile);
   });
   const addTile = document.createElement('div');
   addTile.className = 'auth-account-tile';
   addTile.setAttribute('role', 'listitem');
   const addLink = document.createElement('a');
   addLink.href = '/admin#panel-users';
   addLink.className = 'auth-account-pick auth-account-add';
   addLink.innerHTML = '<span class="auth-tile-avatar" aria-hidden="true">+</span>' +
    '<span class="auth-tile-name">Add viewer</span>' +
    '<span class="auth-tile-user">Create in Admin Users</span>';
   addTile.appendChild(addLink);
   el.authAccountGrid.appendChild(addTile);
   if (el.authLogoutAll) el.authLogoutAll.classList.toggle('hidden', list.length < 2);
  }

 function setAuthView(mode) {
   const accounts = Array.isArray(state.accounts) ? state.accounts : [];
   const target = mode || (accounts.length ? 'profiles' : 'signin');
   const showProfiles = target === 'profiles' && accounts.length > 0;
   if (el.authProfilesView) el.authProfilesView.classList.toggle('hidden', !showProfiles);
   if (el.authSigninView) el.authSigninView.classList.toggle('hidden', showProfiles);
   if (el.authBackLibrary) el.authBackLibrary.classList.toggle('hidden', !state.authUser);
   if (el.authGateFooter) {
    const name = (el.serverName && el.serverName.textContent) || 'LiteJelly';
    const ver = state.serverVersion ? (' v' + state.serverVersion) : '';
    el.authGateFooter.textContent = showProfiles
     ? 'All folders available \u2022 User Mode enabled'
     : (name + ver);
   }
   if (showProfiles) {
   stopQuickConnect();
   renderAuthProfiles();
   const firstTile = el.authAccountGrid && el.authAccountGrid.querySelector('.auth-account-pick');
   if (firstTile) firstTile.focus();
   else if (el.authAddAccount) el.authAddAccount.focus();
   } else {
   if (el.authShowProfiles) el.authShowProfiles.classList.toggle('hidden', !accounts.length);
   if (el.authNoUsersNote) {
    if (!state.hasAdmin) {
     el.authNoUsersNote.innerHTML = 'Server setup is not finished yet. Run the 3-step onboarding wizard first.' +
      '<div><a class="identify-btn identify-btn-primary auth-notice-cta" href="/admin">Start Initial Setup</a></div>';
     el.authNoUsersNote.classList.remove('hidden');
    } else if (!state.hasUsers) {
     el.authNoUsersNote.innerHTML = 'No viewer accounts exist yet. Create one in <a href="/admin">Admin Settings</a> (the server admin account cannot be used to watch).';
     el.authNoUsersNote.classList.remove('hidden');
    } else {
     el.authNoUsersNote.classList.add('hidden');
    }
   }
   if (el.authUsername) el.authUsername.focus();
   refreshQuickConnect();
  }
  }

 function openAuthGate(mode) {
   if (!el.authGate) return;
   if (!authGateOpen() && document.activeElement && document.activeElement !== document.body) {
   state.authReturnFocus = document.activeElement;
   } else if (!authGateOpen()) {
   state.authReturnFocus = null;
  }
   el.loading.classList.add('hidden');
   if (el.library) el.library.classList.remove('is-loading');
   if (el.authError) {
   el.authError.textContent = '';
   el.authError.classList.add('hidden');
  }
   document.body.classList.add('auth-screen');
   el.authGate.classList.remove('hidden');
   setAuthView(mode);
  }

 function closeAuthGate(restoreFocus) {
   stopQuickConnect();
   document.body.classList.remove('auth-screen');
   if (el.authGate) el.authGate.classList.add('hidden');
   if (el.authPassword) el.authPassword.value = '';
   refreshPillGliders(true);
   const target = state.authReturnFocus;
   state.authReturnFocus = null;
   if (restoreFocus) {
   restoreElementFocus(target, el.accountBtn);
  }
  }

 function renderUserMenuButton(label, sub, signedIn) {
   if (!el.accountBtn) return;
   const text = label || 'Menu';
   const av = document.createElement('span');
   av.className = 'account-avatar';
   av.setAttribute('aria-hidden', 'true');
   av.textContent = text.slice(0, 1).toUpperCase();
   el.accountBtn.replaceChildren(av);
   el.accountBtn.setAttribute('aria-label', 'User menu: ' + text);
   el.accountBtn.title = text + ' — Account menu';
   el.accountBtn.classList.remove('hidden');
   if (el.userMenuName) el.userMenuName.textContent = text;
   if (el.userMenuSub) el.userMenuSub.textContent = sub || '';
   const canSwitch = signedIn || state.viewers.length > 1 || state.hasUsers;
   if (el.menuSwitchUser) el.menuSwitchUser.classList.toggle('hidden', !canSwitch);
   if (el.menuLogout) el.menuLogout.classList.toggle('hidden', !signedIn);
   if (el.menuLogoutDivider) el.menuLogoutDivider.classList.toggle('hidden', !signedIn);
  }

 function completeSignedIn(user, prefs, accounts) {
   closeAuthGate();
   state.authUser = user;
   state.justSignedIn = true;
   state.hasUsers = true;
   if (Array.isArray(accounts)) state.accounts = accounts;
   const profileId = user.profile_id || 1;
   const label = user.display_name || user.username || 'Account';
   const roleLabel = user.role === 'admin' ? 'Admin' : 'Member';
   state.viewer = { id: profileId, name: label };
   state.viewers = [state.viewer];
   applyPreferences(prefs);
   renderViewerButton();
   renderUserMenuButton(label, '@' + user.username + ' \u2022 ' + roleLabel, true);
   loadConfig();
   loadLibrary();
   connectEvents();
   if (state.pendingPairCode) {
   const code = state.pendingPairCode;
   state.pendingPairCode = '';
   window.location.href = '/user?pair=' + encodeURIComponent(code);
  }
  }

 async function switchAccount(sid) {
   if (!sid) return;
   try {
   const { ok, data } = await postJSONData(API.authSwitch, { sid: sid });
   if (!ok || !data.ok) {
    showToast(data.error || 'Please sign in again.', 3000);
    state.accounts = (state.accounts || []).filter(a => a.sid !== sid);
    setAuthView(state.accounts.length ? 'profiles' : 'signin');
    return;
   }
   completeSignedIn(data.user, data.preferences || {}, data.accounts || state.accounts);
   } catch (err) {
   showToast('Could not switch account', 3000);
  }
  }

 async function submitAuthLogin(event) {
   event.preventDefault();
   if (!el.authUsername || !el.authPassword) return;
   const username = el.authUsername.value.trim();
   const password = el.authPassword.value;
   if (!username || !password) return;
   if (el.authSubmit) el.authSubmit.disabled = true;
   if (el.authError) {
   el.authError.textContent = '';
   el.authError.classList.add('hidden');
  }
   try {
   const { ok, data } = await postJSONData(API.authLogin, { username: username, password: password });
   if (!ok || !data.ok) {
    const msg = (data.errors && data.errors[0]) || data.error || 'Sign-in failed';
    if (el.authError) {
     el.authError.textContent = msg;
     el.authError.classList.remove('hidden');
    }
    return;
   }
   el.authUsername.value = '';
   completeSignedIn(data.user, data.preferences || {}, data.accounts || []);
   } catch (err) {
   if (el.authError) {
    el.authError.textContent = 'Could not reach server';
    el.authError.classList.remove('hidden');
   }
   } finally {
   if (el.authSubmit) el.authSubmit.disabled = false;
  }
  }

 function userMenuOpen() {
   return !!el.userMenu && !el.userMenu.classList.contains('hidden');
  }

 function visibleUserMenuItems() {
   if (!el.userMenu) return [];
   return $$('[role="menuitem"]', el.userMenu).filter(node => !node.classList.contains('hidden') && node.offsetParent !== null);
  }

 function openUserMenu(focusFirst) {
   if (!el.userMenu || !el.accountBtn) return;
   el.userMenu.style.left = '';
   el.userMenu.style.right = '';
   el.userMenu.classList.remove('hidden');
   el.accountBtn.setAttribute('aria-expanded', 'true');
   const rect = el.userMenu.getBoundingClientRect();
   if (rect.left < 12) {
   el.userMenu.style.left = '0';
   el.userMenu.style.right = 'auto';
   const flipped = el.userMenu.getBoundingClientRect();
   if (flipped.right > window.innerWidth - 12) {
    const shift = Math.max(12 - flipped.left, window.innerWidth - 12 - flipped.right);
    el.userMenu.style.left = shift + 'px';
   }
  }
   if (focusFirst) {
   const items = visibleUserMenuItems();
   if (items.length) items[0].focus();
  }
  }

 function closeUserMenu(restoreFocus) {
   if (!userMenuOpen()) return;
   el.userMenu.classList.add('hidden');
   if (el.accountBtn) el.accountBtn.setAttribute('aria-expanded', 'false');
   if (restoreFocus && el.accountBtn) el.accountBtn.focus();
  }

 // --- Watch-progress trackers: tracker-sheet.js loads on first use ---------
 let trackerSheetP = null;
 function openTrackersModal(itemId, mediaKind, itemTitle, season) {
   const returnFocus = document.activeElement;
   trackerSheetP = trackerSheetP || new Promise(function (resolve, reject) {
    const s = document.createElement('script'); s.src = '/static/tracker-sheet.js';
    s.onload = () => resolve(window.LiteJelly.openTrackerSheet);
    s.onerror = () => { trackerSheetP = null; reject(new Error('Could not load trackers')); };
    document.head.appendChild(s);
   });
   trackerSheetP.then(open => open({
    itemId, title: itemTitle, kind: mediaKind, season: season != null ? season : null,
    returnFocus, toast: m => showToast(m, 3200),
    profile: state.viewer ? state.viewer.id : null, onLocalChange: () => loadLibrary({ silent: true })
   }), err => showToast(err.message, 3000));
  }
 // Opening a show quietly syncs linked trackers (the server rate-limits this).
 function autoTrackerSync(itemId, season) {
   let url = '/api/trackers/sheet?auto=1&id=' + encodeURIComponent(itemId);
   if (season != null) url += '&season=' + encodeURIComponent(String(season));
   getJSON(withViewer(url)).then(d => {
    const a = d && d.applied;
    if (!a || !a.marked) return;
    showToast('Marked ' + a.marked + ' watched from ' + (a.from || []).join(' & '), 3200);
    loadLibrary({ silent: true });
   }, () => {});
  }

 function clearActiveViewerState() {
   if (state.eventSource) {
   state.eventSource.close();
   state.eventSource = null;
  }
   state.authUser = null;
   state.viewer = null;
   state.viewers = [];
   state.videos = [];
   state.preferences = {};
   applyTheme(DEFAULT_THEME, false);
   if (el.accountBtn) el.accountBtn.classList.add('hidden');
   closeUserMenu(false);
  }

 async function signOutAccount(sid) {
   let data = {};
   try {
   const resp = await postJSON(API.authLogout, sid ? { sid: sid } : {});
   if (resp.ok) data = await resp.json();
   } catch (err) { /* ignore network errors during sign-out */ }
   state.accounts = Array.isArray(data.accounts) ? data.accounts : [];
   const loggedOutCurrent = !sid || data.signed_out_active;
   if (loggedOutCurrent) {
   clearActiveViewerState();
   openAuthGate(state.accounts.length ? 'profiles' : 'signin');
   } else if (authGateOpen()) {
   setAuthView(state.accounts.length ? 'profiles' : 'signin');
  }
  }

 async function signOutAllAccounts() {
   try {
   await postJSON(API.authLogout, { all: true });
   } catch (err) { /* ignore network errors */ }
   state.accounts = [];
   clearActiveViewerState();
   openAuthGate('signin');
  }

 function signOutViewer() {
   signOutAccount('');
  }

 async function startViewer() {
   try {
   const session = await getJSON(API.authSession);
   state.authRequired = !!session.auth_required;
   state.hasUsers = session.has_users !== false;
   state.hasAdmin = session.has_admin !== false;
   state.accounts = Array.isArray(session.accounts) ? session.accounts : [];
   if (session.authenticated && session.user) {
    completeSignedIn(session.user, session.preferences || {}, state.accounts);
    return;
   }
   if (session.auth_required) {
    openAuthGate(state.accounts.length ? 'profiles' : 'signin');
    return;
   }
   } catch (err) { /* fall back to profile picker on older servers */ }

   if (el.accountBtn) el.accountBtn.classList.add('hidden');
   try {
   const data = await getJSON(API.profiles);
   state.viewers = Array.isArray(data.profiles) ? data.profiles : [];
   } catch (err) {
   state.viewers = [];
  }
   const saved = storedViewer();
   const known = state.viewers.find(viewer => String(viewer.id) === saved);
   if (known) {
   chooseViewer(known, false);
   } else if (state.viewers.length > 1) {
   openViewerPicker();
   } else {
   // One profile, or none reachable: the server's default is the right one.
   // Not remembered, so adding a second profile brings the picker up here.
   state.viewer = state.viewers[0] || null;
   renderViewerButton();
   renderUserMenuButton((state.viewer && state.viewer.name) || 'Menu', 'Local profile', false);
   if (state.viewer) loadProfilePreferences(state.viewer.id);
   loadLibrary();
  }
   connectEvents();
  }

 function chooseViewer(viewer, remember) {
   state.viewer = viewer;
   if (remember) {
   try {
    window.localStorage.setItem(VIEWER_KEY, String(viewer.id));
   } catch (err) { /* private mode: picked again next time */ }
  }
   renderViewerButton();
   renderUserMenuButton((viewer && viewer.name) || 'Menu', 'Local profile', false);
   closeViewerPicker();
   if (viewer && viewer.id) loadProfilePreferences(viewer.id);
   if (closeSeries(true)) syncUrl('replace');
   loadLibrary();
  }

 function renderViewerButton() {
   const show = !state.authUser && state.viewers.length > 1 && !!state.viewer;
   el.viewerBtn.classList.toggle('hidden', !show);
   el.viewerBtn.textContent = show ? state.viewer.name : '';
   el.viewerBtn.title = show ? state.viewer.name + ' \u2014 switch profile' : 'Switch profile';
  }

 function viewerPickerOpen() {
   return !el.viewerPicker.classList.contains('hidden');
  }

 function openViewerPicker() {
   state.viewerPickerReturnFocus = document.activeElement !== document.body ? document.activeElement : el.viewerBtn;
   el.viewerList.replaceChildren();
   let current = null;
   state.viewers.forEach(viewer => {
   const button = document.createElement('button');
   button.type = 'button';
   button.className = 'viewer-choice';
   button.textContent = viewer.name;
   button.dataset.id = viewer.id;
   if (state.viewer && state.viewer.id === viewer.id) {
    button.classList.add('is-current');
    button.setAttribute('aria-current', 'true');
    current = button;
   }
   button.addEventListener('click', () => chooseViewer(viewer, true));
   el.viewerList.appendChild(button);
   });
   el.viewerPicker.classList.remove('hidden');
   const first = current || el.viewerList.firstElementChild;
   if (first) first.focus();
  }

 function closeViewerPicker() {
   if (!viewerPickerOpen()) return;
   el.viewerPicker.classList.add('hidden');
   const target = state.viewerPickerReturnFocus;
   state.viewerPickerReturnFocus = null;
   restoreElementFocus(target, el.viewerBtn);
  }

 function handleViewerPickerKeys(event) {
   if (trapFocus(el.viewerPicker, event)) return;
   const isBack = event.key === 'Escape' || event.key === 'Backspace' ||
         event.key === 'BrowserBack' ||
         event.keyCode === 10009 || event.keyCode === 461;
   if (isBack) {
   event.preventDefault();
   // Before anyone is chosen there is nothing to go back to.
   if (state.viewer) closeViewerPicker();
   return;
  }
   const arrows = ['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'];
   if (arrows.indexOf(event.key) === -1) return;
   event.preventDefault();
   const choices = $$('.viewer-choice', el.viewerList);
   const active = document.activeElement;
   if (choices.indexOf(active) === -1) {
   if (choices.length) choices[0].focus();
   return;
  }
   const next = nearestInDirection(active, choices, event.key);
   if (next) next.focus();
  }

 // --- Library
 async function loadConfig() {
   try {
   const data = await getJSON(API.config);
   if (data.server_name) {
    el.serverName.textContent = data.server_name;
    document.title = data.server_name;
   }
   state.serverVersion = data.version || '';
   if (window.LiteJelly && window.LiteJelly.shell && window.LiteJelly.shell.setServerFooter) {
    window.LiteJelly.shell.setServerFooter(data.server_name || 'LiteJelly', state.serverVersion);
   }
   state.ffmpegAvailable = !!data.ffmpeg_available;
   const prevAllow = state.allowViewerIdentify;
   const prevAdmin = state.isAdmin;
   state.allowViewerIdentify = data.allow_viewer_identify !== false;
   const musicLink = $('#nav-music');
   if (musicLink) musicLink.hidden = !data.has_music;
   const booksLink = $('#nav-books');
   if (booksLink) booksLink.hidden = !data.has_books;
   state.isAdmin = !!data.is_admin;
   if ((prevAllow !== state.allowViewerIdentify || prevAdmin !== state.isAdmin) &&
     state.videos && state.videos.length) {
    applyFilters();
   }
   } catch (err) { /* the library request reports connection problems */ }
  }

 async function loadLibrary(options) {
   const silent = options && options.silent;
   if (!silent) {
   el.loading.classList.remove('hidden');
   if (el.library) {
    el.library.classList.remove('is-handoff');
    el.library.classList.add('is-loading');
   }
  }
   try {
   const data = await getJSON(withViewer(API.library));
   state.justSignedIn = false;
   state.videos = indexForSearch(Array.isArray(data.videos) ? data.videos : []);
   state.progress = data.progress || {};
   state.continueWatching = Array.isArray(data.continue_watching)
    ? data.continue_watching : [];
   state.ffmpegAvailable = !!data.ffmpeg_available;
   const route = !silent ? pendingRoute : null;
   if (route) {
    pendingRoute = null;
    applyBrowseRoute(route);
   }
   renderCategoryChips();
   renderGenreFilter();
   if (!(route && ((route.series && openSeries(route.series, true, route.season))
      || (route.detail && openMovie(route.detail, true))))) {
    applyFilters();
   }
   if (silent && state.detailId && libraryView && libraryView.refreshMovieDetail) {
    libraryView.refreshMovieDetail();
   }
   if (silent && state.seriesId && libraryView && libraryView.refreshSeriesDetail) {
    libraryView.refreshSeriesDetail();
   }
   if (route) {
    if (route.watchId) openVideo(route.watchId, { skipHistory: true });
    syncUrl('replace', state.view === 'PLAYER'
     ? { view: 'PLAYER', videoId: playerSession.videoId }
     : (state.seriesId ? { view: 'SERIES', seriesId: state.seriesId }
      : (state.detailId ? { view: 'FILM', videoId: state.detailId } : null)));
   }
   } catch (err) {
   if (err && err.status === 401) {
    if (state.justSignedIn) {
     state.justSignedIn = false;
     state.authUser = null;
     state.accounts = [];
     openAuthGate('signin');
     if (el.authError) {
      el.authError.textContent = 'Sign-in succeeded, but this browser did not keep the session cookie. Allow cookies for this site and try again.';
      el.authError.classList.remove('hidden');
     }
     return;
    }
    openAuthGate();
    return;
   }
   // Deleted in Settings while this screen was open: ask again.
   if (state.viewer && err.message === 'Unknown profile') {
    forgetViewer();
    startViewer();
    return;
   }
   showToast('Could not load library: ' + err.message, 5000);
   el.emptyTitle.textContent = 'Library unavailable';
   el.emptyHint.textContent = err.message;
   el.emptyState.classList.remove('hidden');
   } finally {
   el.loading.classList.add('hidden');
   if (el.library) {
    el.library.classList.remove('is-loading');
    if (!silent) {
     el.library.classList.remove('is-handoff');
     void el.library.offsetWidth;
     el.library.classList.add('is-handoff');
    }
   }
   refreshPillGliders(true);
  }
  }

 // --- Library view (delegates to static/library-view.js) --------------

 function episodeCode(video) {
   return window.LiteJelly.episodeCode(video);
  }

 function indexForSearch(videos) {
   return libraryView ? libraryView.indexForSearch(videos) : videos;
  }

 function renderCategoryChips() {
   if (libraryView) libraryView.renderCategoryChips();
  }

 function renderGenreFilter() {
   if (libraryView) libraryView.renderGenreFilter();
  }

 function applyFilters() {
   if (libraryView) libraryView.applyFilters();
  }

 function selectCategory(key) {
   if (libraryView) libraryView.selectCategory(key);
  }

 function openSeries(seriesId, skipHistory, season) {
   return libraryView ? libraryView.openSeries(seriesId, skipHistory, season) : false;
  }

 function openMovie(videoId, skipHistory) {
   return libraryView ? libraryView.openMovie(videoId, skipHistory) : false;
  }

 function closeSeries(skipHistory) {
   return libraryView ? libraryView.closeSeries(skipHistory) : false;
  }

 function focusFirstCard() {
   if (libraryView) libraryView.focusFirstCard();
  }

 function setupThumbObserver() {
   if (libraryView) libraryView.setupThumbObserver();
  }

 function renderGrid() {
   if (libraryView) libraryView.renderGrid();
  }

 function syncTopbar() {
   if (libraryView) libraryView.syncTopbar();
  }

 function onRailWheel(event) {
   if (libraryView) libraryView.onRailWheel(event);
  }

 function measureColumns() {
   if (libraryView) libraryView.measureColumns();
  }

 // --- Playback
 function displayTime() {
   if (!state.playback) return 0;
   if (transport && typeof transport.effectiveTime === 'function') {
   return transport.effectiveTime();
  }
   if (state.restartAt !== null) return state.restartAt;
   const current = el.video.currentTime || 0;
   return state.playback.native_seek ? current : state.offset + current;
  }

 function frameTime(mediaTime) {
   if (!state.playback) return 0;
   if (transport && typeof transport.effectiveTime === 'function') {
   return transport.effectiveTime(mediaTime);
  }
   return displayTime();
  }

   /* Rebuilds the plan with one setting changed and resumes where we were.
   *
   * Every caller used to read the clock, await, then call startPlayback. Two
   * of those overlapping raced twice over: the clock reads 0 mid-restart, and
   * the slower response could land last and win. The token makes the newest
   * press the only one that can finish.
   */
 async function restartStream(extra, startAt) {
   const plan = state.playback;
   if (!plan) return null;

   const at = displayTime();
   const targetAt = typeof startAt === 'number' ? startAt : at;
   playerSession.target = typeof startAt === 'number'
    ? startAt
    : (state.pendingSeek !== null ? state.pendingSeek : targetAt);
   playerSession.cancel('source');
   state.restartAt = targetAt;
   const token = ++state.restartToken;
   const operation = playerSession.next('plan');
   el.buffering.classList.remove('hidden');

   try {
   const next = await getJSON(playbackQuery(plan.id, extra), operation.signal);
   if (!playerSession.current(operation) || token !== state.restartToken) return null;
   operation.finished = true;
   startPlayback(next, playerSession.target);
   return next;
   } catch (err) {
   if (!playerSession.current(operation)) return null;
   operation.finished = true;
   if (token === state.restartToken) {
    state.restartAt = null;
    el.buffering.classList.add('hidden');
   }
   throw err;
   }
  }

 function displayDuration() {
   if (!state.playback) return 0;
   if (state.playback.duration > 0) return state.playback.duration;
   return isFinite(el.video.duration) ? el.video.duration : 0;
  }

 const isExt = p => !!(p && (p.is_extension || (p.id && p.id.indexOf('ext:') === 0)));
 let extCtrl = null, extCtrlP = null;
 function loadExtCtrl() {
   return extCtrl ? Promise.resolve(extCtrl) : extCtrlP || (extCtrlP = new Promise(r => {
    const s = document.createElement('script'); s.src = '/static/ext-controls.js'; s.async = true;
    s.onload = () => r(extCtrl = window.LiteJelly.createExtControls({
     state, el, apiUrl: API.extPreferences, postJSON, viewerPayload, trimLabel, restartStream,
     closeServerMenu, closeQualityMenu, updateQualityLabel, renderQualityMenu,
     getTransport: () => transport, showToast
    }));
    s.onerror = () => r(null); document.head.appendChild(s);
   }));
  }
 function playbackQuery(videoId, extra) {
   if (videoId && videoId.indexOf('ext:') === 0) {
    let q = withViewer(API.playback + '?id=' + encodeURIComponent(videoId));
    const srv = extra && 'server' in extra ? extra.server : state.server;
    const at = extra && 'audio_type' in extra ? extra.audio_type : state.audioType;
    const lv = extra && 'quality' in extra ? extra.quality : '';
    if (srv) q += '&server=' + encodeURIComponent(srv);
    if (at) q += '&audio_type=' + encodeURIComponent(at);
    if (lv) q += '&quality=' + encodeURIComponent(lv);
    return q;
   }
   let query = withViewer(API.playback + '?id=' + encodeURIComponent(videoId)) +
   '&quality=' + encodeURIComponent((extra && extra.quality) || state.quality) +
   '&adelay=' + encodeURIComponent(extra && 'adelay' in extra ? extra.adelay : state.audioOffset);
   const audio = extra && 'audio' in extra ? extra.audio : state.audioTrack;
   if (audio >= 0) query += '&audio=' + encodeURIComponent(audio);
   const level = extra && 'level' in extra ? extra.level : state.audioLevel;
   if (level && level !== 'off') query += '&level=' + encodeURIComponent(level);
   const subtitle = extra && 'sub' in extra ? extra.sub : state.burnSubtitle;
   if (subtitle) query += '&sub=' + encodeURIComponent(subtitle);
   if (extra && extra.compat) query += '&compat=1';
   const c = capsParam();
   if (c) query += '&caps=' + encodeURIComponent(c);
   return query;
  }
 let capsLoaded = 0, capsP = null;
 function capsParam() {
  if (!capsLoaded) {
   capsLoaded = 1;
   capsP = new Promise(r => { const s = document.createElement('script'); s.src = '/static/capabilities.js'; s.async = 1; s.onload = () => { const p = window.LiteJelly && window.LiteJelly.capsReady; if (p && p.then) p.then(r, r); else r(); }; s.onerror = r; document.head.appendChild(s); });
  }
  try { const v = sessionStorage.getItem('litejelly_caps_v2') || ''; return v === 'none' ? '' : v; } catch (e) { return ''; }
 }
 if (window.requestIdleCallback) window.requestIdleCallback(capsParam); else setTimeout(capsParam, 400);

 async function openVideo(videoId, options) {
   let video = state.videos.find(item => item.id === videoId);
   if (!video && videoId && videoId.indexOf('ext:') === 0) {
    video = { id: videoId, title: 'Loading...', category: 'anime' };
   }
   if (!video) return;

   if (state.extTriedVideoId !== videoId) {
    state.extTriedVideoId = videoId;
    state.extTriedServers = [];
   }
   if (!(options && options.skipSave) && state.playback) saveProgress(true);
   playerSession.begin(videoId);
   resetSeekBurst();
   loadVideoTiming(videoId);
   state.burnSubtitle = '';
   state.autoplayBlocked = false;
   const operation = playerSession.next('plan');
   mseTeardown();
   clearSubtitleTracks();
   stopSubtitleTicker();
   el.video.pause();
   el.video.removeAttribute('src');
   cancelUpNext();
   updateOsdHeader(video, null);
   el.osdBadge.textContent = 'Loading...';
   if (playerStats) playerStats.reset();
   showPlayerView(videoId, options);
   el.buffering.classList.remove('hidden');
   showOSD(true);

   const planStart = Date.now();
   if (!capsParam() && capsP) await Promise.race([capsP, new Promise(r => setTimeout(r, 150))]);
   const modulesP = ensurePlayerModules();
   const planUrl = playbackQuery(videoId, { audio: -1 });
   try {
   let plan = takePreloadedPlan(videoId, planUrl);
   if (!plan) {
    [plan] = await Promise.all([getJSON(planUrl, operation.signal), modulesP]);
   } else {
    await modulesP;
   }
   if (!playerSession.current(operation)) return;
   if (playerStats) playerStats.markPlan(Date.now() - planStart);
   operation.finished = true;
   startPlayback(plan);
   } catch (err) {
   if (!playerSession.current(operation)) return;
   el.buffering.classList.add('hidden');
   if (state.returnUrl) { try { sessionStorage.setItem('lj_ext_err', err.message); } catch (e) {} }
   showToast('Cannot play this file: ' + err.message, 5000);
   exitPlayer();
  }
  }

 // --- Up next

 // How long before the end the next episode is offered, when the credits
 // position is not known.
 const UP_NEXT_LEAD = 30;
 const PRELOAD_PLAN_LEAD = 45;
 const PRELOAD_PLAN_TTL_MS = 120000;
 let preloadedPlan = null;
 let preloadingUrl = '';

 function takePreloadedPlan(videoId, url) {
   const cached = preloadedPlan;
   preloadedPlan = null;
   if (!cached || cached.id !== videoId || cached.url !== url) return null;
   if (Date.now() - cached.at > PRELOAD_PLAN_TTL_MS) return null;
   return cached.plan;
 }

 function clearPreloadedPlan() {
   preloadedPlan = null;
   preloadingUrl = '';
 }

 function preloadNextPlan(nextId) {
   if (!nextId) return;
   const url = playbackQuery(nextId, { audio: -1 });
   if (preloadingUrl === url) return;
   if (preloadedPlan && preloadedPlan.id === nextId && preloadedPlan.url === url &&
       Date.now() - preloadedPlan.at <= PRELOAD_PLAN_TTL_MS) return;
   preloadingUrl = url;
   getJSON(url).then(plan => {
    if (preloadingUrl !== url) return;
    preloadingUrl = '';
    if (plan && plan.id === nextId) {
     preloadedPlan = { id: nextId, url: url, plan: plan, at: Date.now() };
    }
   }).catch(() => {
    if (preloadingUrl === url) preloadingUrl = '';
   });
 }

 function shouldFinishOnNext(plan, position, duration) {
   if (!plan || !duration || duration <= 0) return false;
   if (position >= duration * 0.80) return true;
   const segments = plan.skip_segments || [];
   for (let i = 0; i < segments.length; i++) {
    const seg = segments[i];
    if (seg && seg.kind === 'credits' && position >= seg.start) return true;
   }
   return false;
  }

 function playSibling(key) {
   const target = state.playback && state.playback[key];
   if (!target) return;
   const finishCurrent = key === 'next_id' && shouldFinishOnNext(
    state.playback, displayTime(), displayDuration()
   );
   saveProgress(true, finishCurrent);
   openVideo(target, { skipSave: true });
  }

 function syncEpisodeButtons(plan) {
   el.btnPrevEpisode.classList.toggle('hidden', !(plan && plan.prev_id));
   el.btnNextEpisode.classList.toggle('hidden', !(plan && plan.next_id));
  }

 // --- Skip intro / credits

 function currentSkipSegment() {
   const plan = state.playback;
   if (!plan || !plan.skip_segments || !plan.skip_segments.length) return null;
   const now = displayTime();
   for (let i = 0; i < plan.skip_segments.length; i++) {
   const segment = plan.skip_segments[i];
   // Stop offering it in the last couple of seconds, or the button flickers
   // away just as someone reaches for it.
   if (now >= segment.start && now < segment.end - 1) return segment;
  }
   return null;
  }

 const AUTO_DISMISS_MS = 10000;

 function skipSegmentKey(segment) {
   return (segment.kind || 'intro') + ':' + segment.start + ':' + segment.end;
  }

 function hideSkipButton() {
   clearTimeout(state.skipTimer);
   state.skipTimer = null;
   el.skipSegment.classList.remove('is-counting');
   el.skipSegment.classList.add('hidden');
   state.skipSegment = null;
  }

 function syncSkipButton() {
   if (state.view !== 'PLAYER' || pendingUpNext()) {
   hideSkipButton();
   return;
  }
   const segment = currentSkipSegment();
   if (!segment) {
   hideSkipButton();
   state.dismissedSkipKey = '';
   return;
  }
   const key = skipSegmentKey(segment);
   if (key === state.dismissedSkipKey) {
   hideSkipButton();
   return;
  }
   if (state.skipSegment !== segment) {
   state.skipSegment = segment;
   if (el.skipSegmentLabel) el.skipSegmentLabel.textContent = segment.label;
   el.skipSegment.setAttribute('aria-label', segment.label);
   el.skipSegment.classList.remove('hidden', 'is-counting');
   void el.skipSegment.offsetWidth;
   el.skipSegment.classList.add('is-counting');
   clearTimeout(state.skipTimer);
   state.skipTimer = setTimeout(() => {
    state.dismissedSkipKey = key;
    hideSkipButton();
   }, AUTO_DISMISS_MS);
  } else {
   el.skipSegment.classList.remove('hidden');
  }
  }

 function skipCurrentSegment() {
   const segment = state.skipSegment;
   if (!segment) return;
   hideSkipButton();
   // Landing before the end would put us back inside the segment.
   seekTo(segment.end, true);
  }

 // A lookup that was still in flight when playback began; ask again rather
 // than let the episode play as though it had no intro.
 const SKIP_RETRY_DELAYS = [2500, 6000, 15000];

 function cancelSkipRetry() {
   cancelRetry('skipRetry');
  }

 function scheduleSkipRetry(plan, attempt) {
   cancelSkipRetry();
   if (!plan.skip_pending || attempt >= SKIP_RETRY_DELAYS.length) return;
   scheduleRetry('skipRetry', SKIP_RETRY_DELAYS, attempt, async () => {
   if (state.playback !== plan) return;
   try {
    const data = await getJSON(API.skip + '?id=' + encodeURIComponent(plan.id));
    if (state.playback !== plan) return;
    if (data.skip_segments && data.skip_segments.length) {
     plan.skip_segments = data.skip_segments;
     plan.skip_pending = false;
     renderSegmentMarkers(plan);
     syncSkipButton();
     return;
    }
    plan.skip_pending = !!data.skip_pending;
   } catch (err) {
    // Offline or the lookup failed; the episode just has no skip button.
   }
   scheduleSkipRetry(plan, attempt + 1);
   });
  }

 function renderSegmentMarkers(plan) {
   const bar = el.segmentMarkers;
   if (!bar) return;
   while (bar.firstChild) bar.removeChild(bar.firstChild);

   const mediaDur = el.video && isFinite(el.video.duration) && el.video.duration > 0 ? el.video.duration : 0;
   const duration = isExt(plan) && mediaDur > 0
     ? mediaDur
     : ((plan && plan.duration > 0) ? plan.duration : displayDuration());
   bar.dataset.duration = String(duration || 0);
   const segments = (plan && plan.skip_segments) || [];
   if (!duration || !segments.length) return;

   for (let i = 0; i < segments.length; i++) {
   const segment = segments[i];
   const start = Math.max(0, Math.min(1, segment.start / duration));
   const end = Math.max(0, Math.min(1, segment.end / duration));
   if (end <= start) continue;
   const mark = document.createElement('span');
   mark.className = 'segment-mark segment-' + (segment.kind || 'intro');
   mark.style.left = (start * 100).toFixed(3) + '%';
   // Always wide enough to see, however short the segment is.
   mark.style.width = Math.max(0.6, (end - start) * 100).toFixed(3) + '%';
   mark.title = segment.label;
   bar.appendChild(mark);
  }
  }

   /* Up next appears before the episode ends, not after it.
   *
   * Waiting for 'ended' meant the picture went black first, which reads as
   * the app having stopped. Where the credits run to the end of the episode
   * the card comes up with them; when post-credits scenes follow, keep Skip
   * Credits visible during the credits and hold Up Next until the tail.
   */
 const POST_CREDITS_THRESHOLD = 15;

 function upNextLeadIn(duration) {
   const creditsList = ((state.playback && state.playback.skip_segments) || [])
   .filter(segment => segment.kind === 'credits' && segment.start > 0 && segment.start < duration);
   const credits = creditsList.length ? creditsList[creditsList.length - 1] : null;
   if (credits) {
   const tail = credits.end > credits.start ? duration - credits.end : 0;
   if (tail > POST_CREDITS_THRESHOLD) {
    return Math.min(UP_NEXT_LEAD, tail);
   }
   return duration - credits.start;
  }
   return UP_NEXT_LEAD;
  }

 function maybeShowUpNext() {
   const plan = state.playback;
   if (!plan || !plan.next_id) return;

   const duration = displayDuration();
   if (!duration) return;
   const remaining = duration - displayTime();
   if (remaining <= 0) return;

   const lead = upNextLeadIn(duration);
   if (remaining <= Math.max(lead, PRELOAD_PLAN_LEAD)) {
    preloadNextPlan(plan.next_id);
   }
   if (remaining > lead) {
    if (pendingUpNext()) cancelUpNext();
    return;
   }
   if (state.upNextDismissed || pendingUpNext()) return;

   const following = state.videos.find(item => item.id === plan.next_id)
    || (plan.is_extension ? { id: plan.next_id, title: plan.next_title || 'Next episode', is_extension: true } : null);
   if (following) showUpNext(following);
  }

 function showUpNext(video) {
   const name = video.title || video.name || 'Next episode';
   const code = episodeCode(video);
   const parts = [name];
   if (code) parts.push(code);
   if (video.episode_title) parts.push(video.episode_title);
   const fullLabel = 'Next episode: ' + parts.join(' \u00b7 ');
   if (el.upNextPlayLabel) el.upNextPlayLabel.textContent = 'Next episode';
   el.upNextPlay.setAttribute('aria-label', fullLabel);
   el.upNextPlay.title = fullLabel;
   el.upNext.dataset.videoId = video.id;
   el.upNext.classList.remove('hidden', 'is-counting');
   void el.upNext.offsetWidth;
   el.upNext.classList.add('is-counting');

   clearTimeout(state.upNextTimer);
   state.upNextTimer = setTimeout(() => {
    dismissUpNext();
   }, AUTO_DISMISS_MS);
  }

 function cancelUpNext() {
   clearTimeout(state.upNextTimer);
   state.upNextTimer = null;
   el.upNext.classList.remove('is-counting');
   el.upNext.classList.add('hidden');
   el.upNext.removeAttribute('data-video-id');
  }

 function dismissUpNext() {
   // Stay dismissed for the rest of this episode rather than reappearing on
   // the next tick.
   state.upNextDismissed = true;
   cancelUpNext();
  }

 function playUpNext(videoId) {
   const id = videoId || el.upNext.dataset.videoId;
   const finishCurrent = shouldFinishOnNext(state.playback, displayTime(), displayDuration());
   if (state.playback) saveProgress(true, finishCurrent);
   cancelUpNext();
   if (id) openVideo(id, { skipSave: true });
  }

 function pendingUpNext() {
   return !el.upNext.classList.contains('hidden');
  }

 function codecLabel(name) {
   const aliases = { libx264: 'h264', libx265: 'hevc', 'libvpx-vp9': 'vp9', libopus: 'opus' };
   return aliases[name] || name || 'unknown';
  }

 // "Remuxed" only changes the container, which is easy to mistake for a
 // re-encode, so spell out what happens to each stream.
 function updateOsdHeader(video, plan) {
   const v = video || {};
   const epCode = window.LiteJelly.episodeCode ? window.LiteJelly.episodeCode(v) : '';
   const isEp = Boolean(v.series_id || (epCode && v.title));
   if (el.osdSub) {
    el.osdSub.replaceChildren();
    if (isEp) {
     const seriesName = v.series_title || v.title || '';
     if (seriesName) el.osdSub.appendChild(document.createTextNode(seriesName + (epCode ? ' \u2022 ' : '')));
     if (epCode) {
      const code = document.createElement('span');
      code.className = 'osd-ep-code';
      code.textContent = epCode;
      el.osdSub.appendChild(code);
     }
     el.osdSub.classList.toggle('hidden', !seriesName && !epCode);
    } else {
     const subParts = [];
     if (v.year) subParts.push(String(v.year));
     if (v.category === 'anime') subParts.push('Anime');
     else if (v.category === 'movies') subParts.push('Film');
     const subText = subParts.join(' \u2022 ');
     if (subText) el.osdSub.textContent = subText;
     el.osdSub.classList.toggle('hidden', !subText);
    }
   }
   let headline = (plan && plan.title) || v.title || v.name || '';
   if (isEp) {
    headline = v.episode_title || (v.episode != null ? 'Episode ' + v.episode : headline);
   }
   if (el.osdTitle) el.osdTitle.textContent = headline;
  }

 function describePipeline(plan) {
   const lines = [];
   const sourceVideo = codecLabel(plan.video_codec);
   if (plan.video_action === 'copy') {
   lines.push('Video: ' + sourceVideo + ' copied untouched' +
    (plan.height ? ' (' + plan.width + '\u00d7' + plan.height + ')' : ''));
   } else {
   lines.push('Video: ' + sourceVideo + ' re-encoded to ' +
    codecLabel(plan.target_video_codec) +
    (plan.output_height ? ' ' + plan.output_width + '\u00d7' + plan.output_height : ''));
  }

   if (!plan.audio_codec) {
   lines.push('Audio: none');
   } else if (plan.audio_action === 'copy') {
   lines.push('Audio: ' + codecLabel(plan.audio_codec) + ' copied untouched');
   } else {
   lines.push('Audio: ' + codecLabel(plan.audio_codec) + ' converted to ' +
    codecLabel(plan.target_audio_codec));
  }
   return lines.join('\n');
  }

 function describeQuality(plan) {
   const height = plan.output_height || plan.height;
   if (!height) return '';
   const scaled = plan.output_height && plan.height && plan.output_height < plan.height;
   return height + 'p' + (scaled ? ' (from ' + plan.height + 'p)' : '');
  }

 function renderOsdBadge(modeText, detailText) {
   if (!el.osdBadge) return;
   const mode = modeText || '';
   const detail = detailText || '';
   if (!mode || !detail) {
    el.osdBadge.textContent = mode || detail;
    return;
   }
   const frag = document.createDocumentFragment();
   const modeSpan = document.createElement('span');
   modeSpan.className = 'osd-badge-mode';
   modeSpan.textContent = mode;
   const sep = document.createElement('span');
   sep.className = 'osd-badge-sep';
   sep.setAttribute('aria-hidden', 'true');
   sep.textContent = ' \u00b7 ';
   const detailSpan = document.createElement('span');
   detailSpan.className = 'osd-badge-detail';
   detailSpan.textContent = detail;
   frag.appendChild(modeSpan);
   frag.appendChild(sep);
   frag.appendChild(detailSpan);
   el.osdBadge.replaceChildren(frag);
  }

 function startPlayback(plan, startAt) {
   state.playback = plan;
   state.pendingSeek = null;
   state.offset = 0;
   // A fresh play has no target to hold; a restart keeps the one it asked for.
   state.restartAt = typeof startAt === 'number' ? startAt : null;
   // The chosen subtitle is deliberately left alone: only a fresh play picks
   // one, in buildSubtitleMenu. Clearing it here disabled the track, and a
   // disabled track throws its cues away and has to fetch them again.
   // Every request that builds a plan sends the current delay, so whatever
   // is playing now is running with it.
   state.appliedAudioOffset = state.audioOffset;
   state.lastSavedPosition = -1;
   state.upNextDismissed = false;
   state.dismissedSkipKey = '';
   hideSkipButton();
   cancelUpNext();
   startSubtitleTicker();
   state.qualities = Array.isArray(plan.qualities) ? plan.qualities : [];
   state.hlsLevels = []; state.hlsLevelIndex = -1;
   if (isExt(plan)) {
    state.server = plan.server || ''; state.audioType = plan.audio_type || '';
    state.extQuality = plan.quality || 'Auto'; state.extFallbackNote = plan.fallback_note || '';
    loadExtCtrl().then(c => { if (c && state.playback === plan) c.syncPlan(plan); });
   } else {
    if (plan.quality) state.quality = plan.quality;
    state.server = ''; state.audioType = ''; state.extFallbackNote = '';
    if (el.btnServer) el.btnServer.classList.add('hidden');
   }
   let current = state.videos.find(item => item.id === plan.id);
   if (!current && plan && plan.id && plan.id.indexOf('ext:') === 0) {
    current = { id: plan.id, series_id: plan.item_key, series_title: plan.series_title, title: plan.title, episode_title: plan.title, category: 'anime' };
   }
   state.trackScope = (current && (current.series_id || current.id)) || plan.id;

   updateOsdHeader(current, plan);
   const detail = describeQuality(plan);
   renderOsdBadge(plan.badge || '', detail);
   el.osdBadge.title = describePipeline(plan);
   updateQualityLabel();
   renderQualityMenu();
   syncAudioButton(plan);
   syncEpisodeButtons(plan);
   syncExtOptionRows(plan);
   renderSegmentMarkers(plan);
   scheduleSkipRetry(plan, 0);

   // A restart passes an explicit time; only a fresh play picks a default.
   const fresh = typeof startAt !== 'number';
   if (fresh) {
   resetTrickplay();
   loadTrickplay(plan, 0);
  }
   buildSubtitleMenu(plan, fresh);

   const resume = plan.resume && plan.resume.position > 15 ? plan.resume.position : 0;
   const startTime = typeof startAt === 'number' ? startAt : resume;
   playerSession.target = startTime;
   // Switch to a remembered audio language before starting the stream so we do not
   // play the first 1-2s on the wrong track and immediately restart from 0.
   if (fresh && autoSelectAudio(plan, startTime)) {
    if (startTime > 0 && typeof startAt !== 'number') {
     showToast('Resuming at ' + formatTime(startTime), 3000);
    }
    updateMediaSession(plan);
    updateOSD();
    showOSD();
    return;
   }
   loadSource(startTime, true);

   if (fresh && state.extFallbackNote) {
    showToast(state.extFallbackNote, 3500);
   } else if (startTime > 0 && typeof startAt !== 'number') {
    showToast('Resuming at ' + formatTime(startTime), 3000);
   }

   updateMediaSession(plan);
   updateOSD();
   showOSD();
  }

 // Where a restarted pipe will really begin. Send the requested time as-is:
 // snapping it onto a keyframe makes ffmpeg rewind a whole GOP. Ask only where
 // it will land, so the clock and subtitles match the stream. A forward
 // landing is a verified entry point, so that one is safe to send instead.
 async function resolveLanding(plan, target, forward, signal) {
   let landing = target;
   let ss = target.toFixed(2);
   let verified = true;
   if (target > 0 && plan.exact_seek === false) {
   verified = false;
   try {
    const point = await getJSON(API.seekpoint + '?id=' + encodeURIComponent(plan.id) +
     '&t=' + target.toFixed(2) + '&quality=' + encodeURIComponent(state.quality) +
     (forward ? '&dir=forward' : ''), signal);
    if (typeof point.start === 'number') {
     landing = point.start;
     verified = true;
     if (forward && landing > target) ss = landing.toFixed(3);
    }
   } catch (err) { /* caller checks point.verified before stamping MSE */ }
  }
   return { landing: landing, ss: ss, verified: verified };
  }

 function syncPlayPauseIcon() {
   const paused = el.video.paused;
   $('#icon-play').classList.toggle('hidden', !paused);
   $('#icon-pause').classList.toggle('hidden', paused);
  }

 function beginPlayback(video, operation, skipLoad) {
   playerSession.once(operation, video, 'loadedmetadata', () => {
   if ((state.transport === 'direct' || state.transport === 'mse') && playerSession.target > 0) {
    video.currentTime = playerSession.target;
   }
   });
   playerSession.once(operation, video, 'playing', () => { state.restartAt = null; });
   if (!skipLoad) video.load();
   const started = video.play();
   if (started && started.catch) {
   // A browser refresh without a gesture (or auto-advance) may block unmuted
   // play(). Hide any spinner, flip the center icon to Play, and prompt.
   started.catch(() => {
    if (!playerSession.current(operation)) return;
    state.autoplayBlocked = true;
    el.buffering.classList.add('hidden');
    syncPlayPauseIcon();
    showOSD(true);
    const playBtn = $('#btn-play-pause');
    if (playBtn) playBtn.focus();
    if (playerStats && playerStats.isOpen()) playerStats.syncVisibility();
    showToast('Press play to start', 4000);
   });
  }
  }

 // --- MediaSource transport (delegates to static/transport.js)
 function transportPreference() {
   return (window.LiteJelly && window.LiteJelly.transportPreference) ? window.LiteJelly.transportPreference() : 'auto';
  }

 function mseTeardown() {
   if (transport) transport.teardown();
  }

 function bufferedRangeAt(time) {
   return transport ? transport.bufferedRangeAt(time) : null;
  }

 function watchStall() {
   if (transport) transport.watchStall();
  }

 function loadSource(time, initial, forward) {
   return transport ? transport.load(time, initial, forward) : Promise.resolve();
  }

 function seekTo(seconds, forward) {
   const plan = state.playback;
   if (!plan) return;
   const duration = displayDuration();
   const target = Math.max(0, duration ? Math.min(seconds, duration - 1) : seconds);
   playerSession.target = target;
   playerSession.cancel('source');
   // The clock now belongs to this seek, not to whatever restart was pending.
   state.restartAt = null;

   if (plan.native_seek) {
   el.video.currentTime = target;
   updateOSD();
   return;
  }

   state.pendingSeek = target;
   state.pendingForward = !!forward;
   renderProgress(target, duration, true);
   showSeekPreview(target);
   clearTimeout(state.seekTimer);
   state.seekTimer = setTimeout(() => {
   if (playerSession.planning()) return;
   const value = state.pendingSeek;
   const ahead = state.pendingForward;
   state.pendingSeek = null;
   state.pendingForward = false;
   if (value !== null) {
    hideScrubPreview();
    el.buffering.classList.remove('hidden');
    loadSource(value, false, ahead);
   }
   }, SEEK_COMMIT_DELAY);
  }

 function resetSeekBurst() {
   clearTimeout(state.seekBurstTimer);
   state.seekBurstTimer = null;
   state.seekBurstDelta = 0;
  }

 function seekBy(delta) {
   const base = state.pendingSeek !== null ? state.pendingSeek : displayTime();
   seekTo(base + delta);
   state.seekBurstDelta = (state.seekBurstDelta || 0) + delta;
   clearTimeout(state.seekBurstTimer);
   state.seekBurstTimer = setTimeout(() => {
   state.seekBurstDelta = 0;
   state.seekBurstTimer = null;
  }, SEEK_BURST_WINDOW);
   const total = state.seekBurstDelta;
   showToast((total > 0 ? '+' : '') + total + 's', SEEK_BURST_WINDOW);
   if (state.view === 'PLAYER' && !el.osd.classList.contains('hidden')) showOSD();
  }

 function togglePlayPause() {
   if (el.video.paused) {
   const started = el.video.play();
   if (started && started.catch) started.catch(() => {});
   } else {
   el.video.pause();
  }
  }

 function requestPhoneLandscape() {
   if (state.profile !== 'phone') return;
   if (!fullscreenElement() && el.player) {
    const req = el.player.requestFullscreen || el.player.webkitRequestFullscreen;
    if (req) {
     try {
      const p = req.call(el.player);
      if (p && p.then) {
       p.then(lockPhoneLandscape).catch(() => {});
      } else {
       lockPhoneLandscape();
      }
     } catch (err) { /* gesture or platform blocked */ }
    }
   } else {
    lockPhoneLandscape();
   }
  }

 function releasePhoneLandscape() {
   if (screen.orientation && screen.orientation.unlock) {
    try { screen.orientation.unlock(); } catch (err) {}
   }
  }

 function showPlayerView(videoId, options) {
   const alreadyPlayer = state.view === 'PLAYER';
   const skipHistory = options && options.skipHistory;
   const video = state.videos.find(item => item.id === videoId);
   const enteredFromHome = !!(video && video.series_id && state.seriesId !== video.series_id);
   if (enteredFromHome) {
    state.seriesId = video.series_id;
    state.season = 'all';
    state.detailId = null;
    state.playerNeedsSeriesRender = true;
   }
   state.view = 'PLAYER';
   if (isPipActive()) exitPip();
   ensureDocPip();
   el.library.classList.add('hidden');
   el.player.classList.remove('hidden');
   document.body.classList.add('playing');
   if (window.getSelection) { try { window.getSelection().removeAllRanges(); } catch (_) {} }
   requestPhoneLandscape();
   if (!skipHistory && !alreadyPlayer && (!history.state || history.state.view !== 'PLAYER')) {
   if (enteredFromHome && window.history && history.pushState) {
    history.pushState({ view: 'SERIES', seriesId: state.seriesId, pushed: true }, '',
     window.location.pathname + '?series=' + encodeURIComponent(state.seriesId));
   }
   state.canPopPlayer = true;
   const ps = state.seriesId ? { view: 'PLAYER', videoId: videoId, seriesId: state.seriesId } : { view: 'PLAYER', videoId: videoId };
   syncUrl('push', ps);
   } else {
   const ps = state.seriesId ? { view: 'PLAYER', videoId: videoId, seriesId: state.seriesId } : { view: 'PLAYER', videoId: videoId };
   syncUrl('replace', ps);
  }
   if (playerStats) playerStats.syncVisibility();
  }

 function exitPlayer(skipHistory) {
   clearPreloadedPlan();
   hidePausedIdleOverlay();
   cancelUpNext();
   cancelSkipRetry();
   resetTrickplay();
   hideScrubPreview();
   hideSkipButton();
   state.dismissedSkipKey = '';
   saveProgress(true);
   playerSession.end();
   clearTimeout(state.seekTimer);
   resetSeekBurst();
   state.pendingSeek = null;

   const video = el.video;
   exitPip();
   video.pause();
   mseTeardown();
   video.removeAttribute('src');
   video.load();
   clearSubtitleTracks();
   stopSubtitleTicker();
   state.subtitleTracks = [];
   state.activeSubtitle = 'off';

   state.playback = null;
   state.offset = 0;
   state.restartAt = null;
   state.autoplayBlocked = false;
   state.view = 'LIBRARY';
   if (playerStats) playerStats.syncVisibility();
   el.player.classList.add('hidden');
   el.player.classList.remove('idle');
   el.library.classList.remove('hidden');
   el.buffering.classList.add('hidden');
   document.body.classList.remove('playing');
   releasePhoneLandscape();
   hideOSD();
   closeMenus();
   releaseWakeLock();
   if (state.playerNeedsSeriesRender && state.seriesId && libraryView && libraryView.openSeries) {
    state.playerNeedsSeriesRender = false;
    libraryView.openSeries(state.seriesId, true, state.season);
   } else {
    state.playerNeedsSeriesRender = false;
    renderGrid();
   }
   // The resume rail is built server-side, so refresh it rather than guessing.
   loadLibrary({ silent: true });

   if (state.returnUrl) {
    const dest = state.returnUrl;
    state.returnUrl = '';
    if (window.history && history.state && history.state.view === 'PLAYER') {
     window.location.replace(dest);
    } else {
     window.location.href = dest;
    }
    return;
   }
   const canPop = state.canPopPlayer || !!(window.history && history.state && history.state.pushed);
   state.canPopPlayer = false;
   if (!skipHistory && canPop && history.state && history.state.view === 'PLAYER') {
   history.back();
   } else if (!skipHistory) {
   syncUrl('replace', state.seriesId
    ? { view: 'SERIES', seriesId: state.seriesId }
    : (state.detailId ? { view: 'FILM', videoId: state.detailId } : null));
  }
  }

 // --- Subtitles (delegates to static/subtitles.js)
 function clearSubtitleTracks() {
   if (subtitles) subtitles.clearTracks();
  }

 function startSubtitleTicker() {
   if (subtitles) subtitles.startTicker();
  }

 function stopSubtitleTicker() {
   if (subtitles) subtitles.stopTicker();
  }

 function placeSubtitleLayer() {
   if (subtitles) subtitles.placeLayer();
  }

 function attachSubtitleTracks(force) {
   if (subtitles) subtitles.attachTracks(force);
  }

 function renderSubtitleFrame() {
   if (subtitles) subtitles.renderFrame();
  }

 function paintCues(cues) {
   if (subtitles) subtitles.paintCues(cues);
  }

 function trackPref() {
   return subtitles ? subtitles.trackPref() : null;
  }

 function writeTrackPref(patch) {
   if (subtitles) subtitles.writeTrackPref(patch);
  }

 function forgetTrackPref() {
   if (subtitles) subtitles.forgetTrackPref();
  }

 function appendPrefNote(menu, remembered) {
   if (subtitles) subtitles.appendPrefNote(menu, remembered);
  }

 function buildSubtitleMenu(plan, autoSelect) {
   if (subtitles) subtitles.buildMenu(plan, autoSelect);
  }

 function renderSubtitleMenu() {
   if (subtitles) subtitles.renderMenu();
  }

 function trimLabel(text, limit) {
   return (window.LiteJelly && window.LiteJelly.trimLabel) ? window.LiteJelly.trimLabel(text, limit) : String(text || '');
  }

 function pickSubtitleFile() {
   if (subtitles) subtitles.pickFile();
  }

 function onSubtitleFileChosen() {
   if (subtitles) subtitles.onFileChosen();
  }

 function openSubtitleSearch() {
   if (subtitles) subtitles.openSearch();
  }

 function searchPanelOpen() {
   return !!(subtitles && subtitles.searchPanelOpen());
  }

 function closeSubtitleSearch(restoreFocus) {
   if (subtitles) subtitles.closeSearch(restoreFocus);
  }

 function runSubtitleSearch() {
   if (subtitles) subtitles.runSearch();
  }

 function fetchSubtitle(fileId, language) {
   if (subtitles) subtitles.fetch(fileId, language);
  }

 function selectSubtitle(trackId, silent) {
   if (subtitles) subtitles.select(trackId, silent);
  }

 function resetSubtitlePref() {
   if (subtitles) subtitles.resetPref();
  }

 function toggleSubtitleMenu() {
   if (menus) menus.toggle('subtitle');
  }

 function closeSubtitleMenu() {
   if (menus) menus.close('subtitle', false);
  }

 // --- Audio tracks

 // A dual-audio show should keep the language across episodes, so the choice
 // is remembered by language rather than by track number: the dub is not
 // always the same stream in every file. The tracks are only known once the
 // plan arrives, so a mismatch costs one extra request.
 function autoSelectAudio(plan, startTime) {
   if (!plan.audio_tracks || plan.audio_tracks.length < 2) return false;
   const pref = trackPref();
   const saved = pref && pref.audio;
   if (!saved) return false;
   const active = plan.audio_tracks.find(t => t.index === plan.audio);
   if (active && (active.language || '').toLowerCase() === saved.toLowerCase()) return false;
   const match = plan.audio_tracks.find(
   t => (t.language || '').toLowerCase() === saved.toLowerCase());
   if (!match) return false;
   selectAudio(match.index, true, startTime);
   return true;
  }

 function syncAudioButton(plan) {
   state.audioTracks = (plan && plan.audio_tracks) || [];
   state.audioTrack = plan && typeof plan.audio === 'number' ? plan.audio : -1;
   // One track is not a choice; the button would only be in the way.
   el.btnAudio.classList.toggle('hidden', state.audioTracks.length < 2);
   updateAudioLabel();
  }

 function updateAudioLabel() {
   const active = state.audioTracks.find(t => t.index === state.audioTrack);
   const full = active ? active.label : 'Default';
   el.audioLabel.textContent = trimLabel(active ? (active.language || active.label) : 'Audio', 8);
   el.btnAudio.title = 'Audio: ' + full;
  }

 function renderAudioMenu() {
   const menu = el.audioMenu;
   menu.replaceChildren();
   menu.appendChild(window.LiteJelly.popupHeading('Audio'));

   state.audioTracks.forEach(track => {
   const item = window.LiteJelly.popupItem({
    role: 'menuitemradio',
    checked: state.audioTrack === track.index,
    label: track.label,
    detail: track.codec + (track.default ? ' \u00b7 Default' : '')
   });
   item.dataset.audioIndex = String(track.index);
   menu.appendChild(item);
   });

   const pref = trackPref();
   appendPrefNote(menu, pref && pref.audio);
  }

 async function selectAudio(index, silent, startAt) {
   const plan = state.playback;
   closeAudioMenu();
   if (!plan || index === state.audioTrack) return;

   const track = state.audioTracks.find(t => t.index === index);
   state.audioTrack = index;
   if (!silent && track && track.language) writeTrackPref({ audio: track.language });

   try {
   const next = await restartStream({ audio: index }, startAt);
   if (!next) return;
   if (!silent) showToast('Audio: ' + (track ? track.label : 'default'), 2500);
   } catch (err) {
   showToast('Could not switch audio: ' + err.message, 4000);
   }
  }

 function toggleAudioMenu() {
   if (menus) menus.toggle('audio');
  }

 function closeAudioMenu() {
   if (menus) menus.close('audio', false);
  }

 function resetAudioPref() {
   forgetTrackPref();
   const fallback = state.audioTracks.find(t => t.default) || state.audioTracks[0];
   showToast('Using the file\u2019s own tracks', 2000);
   if (fallback && fallback.index !== state.audioTrack) selectAudio(fallback.index, true);
   else { renderAudioMenu(); closeAudioMenu(); }
  }

 function renderServerMenu() { loadExtCtrl().then(c => c && c.renderServerMenu()); }
 function closeServerMenu() { if (menus) menus.close('server', false); }
 function onHlsLevels(l, i) { if (isExt(state.playback)) loadExtCtrl().then(c => c && isExt(state.playback) && c.onHlsLevels(l, i)); }

 // --- Quality
 function updateQualityLabel() {
   if (isExt(state.playback)) {
    const a = state.hlsLevelIndex >= 0 ? state.hlsLevels.find(lv => lv.index === state.hlsLevelIndex) : null;
    el.qualityLabel.textContent = (state.hlsLevels.length > 1 && a) ? a.label : (state.extQuality || 'Auto');
    return;
   }
   const level = state.qualities.find(item => item.id === state.quality);
   el.qualityLabel.textContent = level ? level.label : 'Auto';
  }

 function renderQualityMenu() {
   const menu = el.qualityMenu, plan = state.playback;
   if (isExt(plan)) { loadExtCtrl().then(c => c && isExt(state.playback) && c.renderQualityMenu()); return; }
   menu.replaceChildren();
   menu.appendChild(window.LiteJelly.popupHeading('Quality'));

   state.qualities.forEach(level => {
   let hint = '';
   if (level.id === 'auto') hint = 'Server default';
   else if (level.id === 'original') {
    hint = plan && plan.height ? plan.height + 'p, no re-encode' : 'No re-encode';
   } else if (plan && plan.height && level.height >= plan.height) {
    hint = 'Re-encode, same size';
   } else {
    hint = 'Re-encode, smaller';
   }
   const item = window.LiteJelly.popupItem({
    role: 'menuitemradio',
    checked: state.quality === level.id,
    label: level.label,
    detail: hint
   });
   item.dataset.qualityId = level.id;
   menu.appendChild(item);
   });

   if (plan) {
   const note = document.createElement('div');
   note.className = 'popup-note';
   describePipeline(plan).split('\n').forEach(line => {
    const row = document.createElement('div');
    row.textContent = line;
    note.appendChild(row);
   });
   menu.appendChild(note);
  }
  }

 async function selectQuality(qualityId, hlsLevelAttr) {
   const plan = state.playback;
   if (!plan) { closeQualityMenu(); return; }
   if (isExt(plan)) { const c = await loadExtCtrl(); if (c) c.selectQuality(qualityId, hlsLevelAttr); return; }
   if (qualityId === state.quality) { closeQualityMenu(); return; }

   const previousQuality = state.quality;
   state.quality = qualityId;
   try {
   localStorage.setItem('litejelly_quality', qualityId);
   } catch (err) { /* storage unavailable */ }
   closeQualityMenu();
   announce('Switching quality to ' + (qualityId === 'auto' ? 'Auto' : qualityId));

   try {
   const next = await restartStream({ quality: qualityId });
   if (!next) return;
   showToast('Quality: ' + (describeQuality(next) || qualityId), 2500);
   } catch (err) {
   state.quality = previousQuality;
   showToast('Could not switch quality: ' + err.message, 4000);
   }
  }

 function toggleQualityMenu() {
   if (menus) menus.toggle('quality');
  }

 function closeQualityMenu() {
   if (menus) menus.close('quality', false);
  }

 function menusOpen() {
   return !!(menus && menus.isOpen());
  }

 function closeMenus() {
   if (menus) menus.closeAll(false);
   else closeSubtitleSearch();
  }

 function toggleOptionsMenu() {
   if (menus) menus.toggle('options');
  }

 function closeOptionsMenu() {
   if (menus) menus.close('options', false);
  }

 // --- Timing
 const STEP_SIZES = [1, 10, 50, 250, 1000];
 const TIMING_LIMIT = 60000;
 const AUDIO_TIMING_LIMIT = 5000;
 // ffmpeg has to be restarted to change the audio delay, so wait until the
 // nudging has stopped rather than restarting on every press.
 const AUDIO_APPLY_DELAY = 900;

 function timingValue(kind) {
   return kind === 'audio' ? state.audioOffset : state.subtitleOffset;
  }

 function formatDelay(ms) {
   return (ms > 0 ? '+' : '') + ms + ' ms';
  }

 function updateSyncLabel() {
   const parts = [];
   if (state.subtitleOffset) parts.push('Subs ' + formatDelay(state.subtitleOffset));
   if (state.audioOffset) parts.push('Audio ' + formatDelay(state.audioOffset));
   el.timingSummary.textContent = parts.length ? parts.join(', ') : 'In sync';
   el.btnTiming.classList.toggle('adjusted', parts.length > 0);
  }

 function renderTimingMenu() {
   $$('.timing-row', el.timingMenu).forEach(row => {
   const kind = row.dataset.track;
   $('[data-role="value"]', row).textContent = formatDelay(timingValue(kind));
   $('[data-role="step"]', row).textContent = state.timingStep[kind] + ' ms';
   const hint = $('[data-role="audio-hint"]', row);
   if (hint) {
    hint.textContent = state.audioOffset === state.appliedAudioOffset
     ? 'Restarts the stream.' : 'Applying...';
   }
   });
   updateSyncLabel();
  }

 function cycleTimingStep(kind) {
   const next = (STEP_SIZES.indexOf(state.timingStep[kind]) + 1) % STEP_SIZES.length;
   state.timingStep[kind] = STEP_SIZES[next];
   renderTimingMenu();
   announce((kind === 'audio' ? 'Audio' : 'Subtitle') + ' step size ' + state.timingStep[kind] + ' ms');
  }

 function nudgeTiming(kind, direction) {
   const limit = kind === 'audio' ? AUDIO_TIMING_LIMIT : TIMING_LIMIT;
   const amount = direction * state.timingStep[kind];
   const value = Math.max(-limit, Math.min(limit, timingValue(kind) + amount));
   setTiming(kind, value);
  }

 const TIMING_STORAGE_KEY = 'litejelly_timing_by_id';
 const TIMING_STORAGE_LIMIT = 100;

 function readTimingMap() {
   try {
   const raw = localStorage.getItem(TIMING_STORAGE_KEY);
   const parsed = raw ? JSON.parse(raw) : null;
   return parsed && typeof parsed === 'object' ? parsed : {};
   } catch (err) {
   return {};
  }
  }

 function loadVideoTiming(videoId) {
   const entry = videoId ? readTimingMap()[videoId] : null;
   const sub = entry && typeof entry.sub === 'number' && isFinite(entry.sub) ? entry.sub : 0;
   const audio = entry && typeof entry.audio === 'number' && isFinite(entry.audio) ? entry.audio : 0;
   state.subtitleOffset = sub;
   state.audioOffset = audio;
   state.appliedAudioOffset = audio;
   updateSyncLabel();
  }

 function saveVideoTiming(videoId) {
   if (!videoId) return;
   const map = readTimingMap();
   if (!state.subtitleOffset && !state.audioOffset) {
   delete map[videoId];
   } else {
   const keys = Object.keys(map);
   if (keys.length >= TIMING_STORAGE_LIMIT && !map[videoId]) {
    delete map[keys[0]];
   }
   map[videoId] = { sub: state.subtitleOffset, audio: state.audioOffset };
  }
   store(TIMING_STORAGE_KEY, JSON.stringify(map));
  }

 function setTiming(kind, value) {
   const videoId = (state.playback && state.playback.id) || playerSession.videoId;
   if (kind === 'audio') {
   state.audioOffset = value;
   saveVideoTiming(videoId);
   clearTimeout(state.audioApplyTimer);
   state.audioApplyTimer = setTimeout(applyAudioOffset, AUDIO_APPLY_DELAY);
   } else {
   state.subtitleOffset = value;
   saveVideoTiming(videoId);
   // Nothing to refetch: the next frame picks the new cue up.
   state.lastCueKey = null;
   renderSubtitleFrame();
   announce('Subtitle timing ' + formatDelay(value));
  }
   if (kind === 'audio') {
   announce('Audio timing ' + formatDelay(value));
  }
   renderTimingMenu();
  }

 function store(key, value) {
   try {
   localStorage.setItem(key, value);
   } catch (err) { /* storage unavailable */ }
  }

 // --- Dialogue levelling
 //
 // Evens out a film whose whispers are inaudible and whose explosions are
 // not. Measured on a clip alternating loud and quiet passages, the 22 dB
 // gap closes to 10.5 on Boost and 5.5 on Night. It is a filter, so the
 // audio has to be re-encoded and the stream restarts.
 const LEVELS = [
   { id: 'off', label: 'Off' },
   { id: 'boost', label: 'Boost' },
   { id: 'night', label: 'Night' }
 ];

 function updateLevelLabel() {
   syncOptionPillGroup(el.optLevel, state.audioLevel, false);
  }

 function syncExtOptionRows(plan) {
   const ext = isExt(plan);
   const levelRow = el.optLevel && el.optLevel.closest('.opt-group');
   if (levelRow) levelRow.classList.toggle('hidden', ext);
   const transportRow = el.optTransport && el.optTransport.closest('.opt-group');
   if (transportRow) transportRow.classList.toggle('hidden', ext);
  }

 async function setLevel(levelId) {
   if (isExt(state.playback)) return;
   const next = LEVELS.find(item => item.id === levelId) || LEVELS[0];
   if (state.audioLevel === next.id) return;
   state.audioLevel = next.id;
   store('litejelly_audio_level', next.id);
   updateLevelLabel();

   if (!state.playback) return;
   try {
   const updated = await restartStream({ level: next.id });
   if (!updated) return;
   showToast(next.id === 'off' ? 'Dialogue levelling off'
    : 'Dialogue: ' + next.label, 2200);
   } catch (err) {
   showToast('Could not change levelling: ' + err.message, 4000);
   }
  }

 async function cycleLevel() {
   const index = LEVELS.findIndex(item => item.id === state.audioLevel);
   const next = LEVELS[(index + 1) % LEVELS.length];
   return setLevel(next.id);
  }

 // Streams the server does not transcode cannot be shifted, so the menu must not claim it.
 function rejectAudioOffset(plan) {
   state.audioOffset = state.appliedAudioOffset;
   saveVideoTiming(plan.id);
   renderTimingMenu();
   showToast('Audio delay is not available for this stream', 3000);
  }

 async function applyAudioOffset() {
   const plan = state.playback;
   const value = state.audioOffset;
   if (!plan || value === state.appliedAudioOffset) return;
   if (isExt(plan) || !state.ffmpegAvailable) return rejectAudioOffset(plan);

   showToast('Applying audio offset ' + formatDelay(value) + '\u2026', 8000);
   try {
   const next = await restartStream({ adelay: value });
   if (!next) return;
   state.appliedAudioOffset = value;
   showToast('Audio ' + formatDelay(value), 2000);
   } catch (err) {
   showToast('Could not adjust audio: ' + err.message, 4000);
   }
   renderTimingMenu();
  }

 function toggleTimingMenu() {
   if (menus) menus.toggle('timing');
  }

 // --- Progress persistence
 function saveProgress(force, forceFinish) {
   const plan = state.playback;
   if (!plan) return;
   const position = displayTime();
   const duration = displayDuration();
   if (!duration || (!forceFinish && position < 5)) return;

   const now = Date.now();
   if (!force && !forceFinish && now - state.lastSave < PROGRESS_SAVE_INTERVAL) return;
   if (!forceFinish && Math.abs(position - state.lastSavedPosition) < 1) return;
   state.lastSave = now;
   state.lastSavedPosition = position;

   const finished = !!forceFinish || position >= duration * 0.96;
   const payload = viewerPayload({ id: plan.id, position: position, duration: duration });
   if (forceFinish) payload.finished = true;

   state.progress[plan.id] = {
   video_id: plan.id,
   position: finished ? 0 : position,
   duration: duration,
   finished: finished,
   updated_at: now / 1000
   };

   if (force && navigator.sendBeacon) {
   const blob = new Blob([JSON.stringify(payload)], { type: 'application/json' });
   navigator.sendBeacon(API.progress, blob);
   } else {
   postJSON(API.progress, payload).catch(() => {});
  }
  }

 // --- OSD
 function pausedIdleOpen() {
   return !!el.pausedIdleOverlay && !el.pausedIdleOverlay.classList.contains('hidden');
  }

 function clearPausedIdleTimer() {
   clearTimeout(state.pausedIdleTimer);
   state.pausedIdleTimer = null;
  }

 function populatePausedIdleOverlay() {
   if (!el.pausedIdleOverlay) return;
   const plan = state.playback || {};
   const video = state.videos.find(item => item.id === plan.id) || {};
   const seriesTitle = (video.series_id && video.title) || plan.series_title || '';
   const mainTitle = seriesTitle || plan.title || video.title || video.name || '';
   if (el.pausedIdleTitle) el.pausedIdleTitle.textContent = mainTitle;

   let epRow = null;
   if (state.seriesData && Array.isArray(state.seriesData.episodes)) {
   epRow = state.seriesData.episodes.find(e => e.id === plan.id) || null;
  }
   const sNum = video.season != null ? video.season : plan.season;
   const eNum = video.episode != null ? video.episode : plan.episode;
   const epCode = (sNum != null && eNum != null)
   ? 'Season ' + sNum + ': Ep. ' + eNum
   : '';
   if (el.pausedIdleEpCode) {
   el.pausedIdleEpCode.textContent = epCode;
   el.pausedIdleEpCode.classList.toggle('hidden', !epCode);
  }
   const epName = video.episode_title || plan.episode_title || (epRow && epRow.title) || '';
   if (el.pausedIdleEp) {
   el.pausedIdleEp.textContent = epName;
   el.pausedIdleEp.classList.toggle('hidden', !epName);
  }

   let plot = video.plot || plan.plot || '';
   if (!plot && epRow) {
   plot = epRow.plot || state.seriesData.plot || '';
  } else if (!plot && state.seriesData) {
   plot = state.seriesData.plot || '';
  }
   if (!plot && state.detailData && state.detailData.id === plan.id) {
   plot = state.detailData.plot || (state.detailData.metadata && state.detailData.metadata.plot) || '';
  }
   if (el.pausedIdlePlot) {
   el.pausedIdlePlot.textContent = plot;
   el.pausedIdlePlot.classList.toggle('hidden', !plot);
  }
  }

 function showPausedIdleOverlay() {
   clearPausedIdleTimer();
   if (state.view !== 'PLAYER' || !el.video || !el.video.paused || !state.playback || state.scrubbing || pendingUpNext()) return;
   if (menusOpen()) {
   schedulePausedIdle();
   return;
  }
   populatePausedIdleOverlay();
   if (el.pausedIdleOverlay) {
   el.pausedIdleOverlay.classList.remove('hidden');
   el.pausedIdleOverlay.setAttribute('aria-hidden', 'false');
  }
   if (el.player) el.player.classList.add('paused-idle');
   el.osd.classList.add('hidden');
   el.subtitleLayer.classList.remove('raised');
  }

 function hidePausedIdleOverlay() {
   clearPausedIdleTimer();
   if (el.player) el.player.classList.remove('paused-idle');
   if (el.pausedIdleOverlay) {
   el.pausedIdleOverlay.classList.add('hidden');
   el.pausedIdleOverlay.setAttribute('aria-hidden', 'true');
  }
  }

 function dismissPausedIdleOverlay() {
   if (!pausedIdleOpen()) return;
   hidePausedIdleOverlay();
   showOSD(true);
   schedulePausedIdle();
  }

 function schedulePausedIdle() {
   clearPausedIdleTimer();
   if (state.view !== 'PLAYER' || !el.video || !el.video.paused || !state.playback || state.scrubbing || searchPanelOpen()) return;
   state.pausedIdleTimer = setTimeout(showPausedIdleOverlay, PAUSED_IDLE_TIMEOUT);
  }

 function showOSD(sticky) {
   hidePausedIdleOverlay();
   el.osd.classList.remove('hidden');
   el.player.classList.remove('idle');
   el.subtitleLayer.classList.add('raised');
   clearTimeout(state.osdTimer);
   if (el.video && el.video.paused) schedulePausedIdle();
   if (sticky || searchPanelOpen()) return;
   state.osdTimer = setTimeout(() => {
   if (!el.video.paused && !menusOpen() && !searchPanelOpen() && !state.scrubbing) {
    hideOSD();
   }
   }, OSD_TIMEOUT);
  }

 function hideOSD() {
   if (searchPanelOpen()) return;
   clearTimeout(state.osdTimer);
   state.osdTimer = null;
   state.lastPointerMove = 0;
   el.osd.classList.add('hidden');
   el.subtitleLayer.classList.remove('raised');
   // Hiding the chrome should hide the pointer with it.
   if (state.view === 'PLAYER') el.player.classList.add('idle');
  }

 function renderProgress(current, duration, pending) {
   const fraction = duration > 0 ? Math.min(1, current / duration) : 0;
   el.progressFill.style.width = (fraction * 100).toFixed(2) + '%';
   el.currentTime.textContent = formatTime(current);
   el.totalTime.textContent = formatTime(duration);
   el.progressWrap.classList.toggle('pending', !!pending);
   if (!state.scrubbing) {
   el.seekRange.value = String(Math.round(fraction * 1000));
  }
   el.seekRange.setAttribute('aria-valuetext', formatTime(current) + ' of ' + formatTime(duration));
  }

 // --- Scrub previews
 //
 // The server builds one sheet holding every preview frame, so the right
 // cell is shown by moving the background rather than fetching an image per
 // position. Until it exists the bubble is just the time, as before.
 const TRICKPLAY_RETRIES = [4000, 12000, 30000];

 function cancelTrickplay() {
   cancelRetry('trickplayTimer');
  }

 function resetTrickplay() {
   cancelTrickplay();
   state.trickplay = null;
   el.scrubThumb.classList.add('hidden');
   el.scrubThumb.style.backgroundImage = '';
  }

 async function loadTrickplay(plan, attempt) {
   cancelTrickplay();
   const operation = playerSession.next('trickplay');
   try {
   const sheet = await getJSON(API.trickplay + '?id=' + encodeURIComponent(plan.id), operation.signal);
   if (!playerSession.current(operation)) return;
   if (sheet.status === 'ready') {
    state.trickplay = sheet;
    el.scrubThumb.style.width = sheet.tile_width + 'px';
    el.scrubThumb.style.height = sheet.tile_height + 'px';
    el.scrubThumb.style.backgroundImage = 'url("' + sheet.url + '")';
    return;
   }
   if (sheet.status !== 'building' || attempt >= TRICKPLAY_RETRIES.length) return;
   } catch (err) {
   return;
  }
   scheduleRetry('trickplayTimer', TRICKPLAY_RETRIES, attempt, () => {
   if (playerSession.current(operation)) loadTrickplay(plan, attempt + 1);
   });
  }

 function paintScrubThumb(seconds) {
   const sheet = state.trickplay;
   if (!sheet || !sheet.count) {
   el.scrubThumb.classList.add('hidden');
   return;
  }
   const index = Math.max(0, Math.min(sheet.count - 1,
   Math.floor(seconds / sheet.interval)));
   const column = index % sheet.columns;
   const row = Math.floor(index / sheet.columns);
   el.scrubThumb.style.backgroundPosition =
   (-column * sheet.tile_width) + 'px ' + (-row * sheet.tile_height) + 'px';
   el.scrubThumb.classList.remove('hidden');
  }

 function showScrubPreviewAt(seconds, ratio) {
   const rect = el.progressWrap.getBoundingClientRect();
   if (!rect.width) return;
   el.scrubTime.textContent = formatTime(seconds);
   paintScrubThumb(seconds);
   el.scrubPreview.classList.remove('hidden');
   // Measured after the contents are set, and kept inside the bar so the
   // bubble is not clipped at either end.
   const half = el.scrubPreview.offsetWidth / 2;
   const x = Math.max(half, Math.min(rect.width - half, ratio * rect.width));
   el.scrubPreview.style.left = x.toFixed(1) + 'px';
  }

 function showScrubPreview(clientX) {
   const duration = displayDuration();
   if (!duration) return;
   const rect = el.progressWrap.getBoundingClientRect();
   if (!rect.width) return;
   const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
   showScrubPreviewAt(ratio * duration, ratio);
  }

 // A remote has no pointer, so the preview follows the seek being composed.
 function showSeekPreview(seconds) {
   const duration = displayDuration();
   if (!duration) return;
   showScrubPreviewAt(seconds, Math.max(0, Math.min(1, seconds / duration)));
  }

 function hideScrubPreview() {
   el.scrubPreview.classList.add('hidden');
  }

 function updateOSD() {
   if (!state.playback) return;
   syncSkipButton();
   maybeShowUpNext();
   const duration = displayDuration();
   const current = state.pendingSeek !== null ? state.pendingSeek : displayTime();
   renderProgress(current, duration, state.pendingSeek !== null);

   const buffered = el.video.buffered;
   if (buffered && buffered.length && duration > 0) {
   // The range under the playhead, not a stale one left from an earlier seek.
   const range = bufferedRangeAt(el.video.currentTime);
   const end = state.offset + (range ? range.end : buffered.end(buffered.length - 1));
   el.progressBuffered.style.width = Math.min(100, (end / duration) * 100).toFixed(2) + '%';
   } else {
   el.progressBuffered.style.width = '0%';
  }
  }

 function updateMediaSession(plan) {
   if (!('mediaSession' in navigator) || !window.MediaMetadata) return;
   navigator.mediaSession.metadata = new window.MediaMetadata({
   title: plan.title || '',
   artist: plan.badge || '',
   artwork: [{
    src: API.thumbnail + '?id=' + encodeURIComponent(plan.id),
    sizes: '480x270',
    type: 'image/jpeg'
   }]
   });
   const actions = {
   play: () => el.video.play(),
   pause: () => el.video.pause(),
   seekbackward: () => seekBy(-SEEK_SMALL),
   seekforward: () => seekBy(SEEK_SMALL)
   };
   Object.keys(actions).forEach(action => {
   try {
    navigator.mediaSession.setActionHandler(action, actions[action]);
   } catch (err) { /* action unsupported */ }
   });
  }

 // --- Volume, speed, aspect
 function applyVolume(value) {
   el.video.volume = Math.min(1, Math.max(0, value));
   el.video.muted = el.video.volume === 0;
   el.volumeRange.value = String(Math.round(el.video.volume * 100));
   syncMuteIcon();
   try {
   localStorage.setItem('litejelly_volume', String(el.video.volume));
   } catch (err) { /* storage unavailable */ }
  }

   /* Up and down are the volume keys, so they need to say what they did: the
     slider is unreadable from across a room. */
 function nudgeVolume(delta) {
   applyVolume(el.video.volume + delta);
   const level = Math.round(el.video.volume * 100);
   showToast(level === 0 ? 'Muted' : 'Volume ' + level + '%', 900);
  }

 function syncMuteIcon() {
   const muted = el.video.muted || el.video.volume === 0;
   $('#icon-volume').classList.toggle('hidden', muted);
   $('#icon-muted').classList.toggle('hidden', !muted);
   el.btnMute.setAttribute('aria-label', muted ? 'Unmute' : 'Mute');
  }

 function setSpeed(speedVal) {
   const idx = SPEEDS.indexOf(Number(speedVal));
   if (idx < 0) return;
   state.speedIndex = idx;
   const speed = SPEEDS[idx];
   el.video.playbackRate = speed;
   try { localStorage.setItem('litejelly_speed', String(speed)); } catch (err) { /* private mode */ }
   syncOptionPillGroup(el.optSpeed, String(speed), false);
   showToast('Speed ' + speed + 'x', 1500);
  }

 function cycleSpeed() {
   setSpeed(SPEEDS[(state.speedIndex + 1) % SPEEDS.length]);
  }

 function setAspect(mode) {
   state.aspect = mode === 'cover' ? 'cover' : 'contain';
   el.video.style.objectFit = state.aspect;
   placeSubtitleLayer();
   syncOptionPillGroup(el.optAspect, state.aspect, false);
   showToast(state.aspect === 'contain' ? 'Fit screen' : 'Zoom to fill', 1500);
  }

 function toggleAspect() {
   state.aspect = state.aspect === 'contain' ? 'cover' : 'contain';
   el.video.style.objectFit = state.aspect;
   placeSubtitleLayer();
   syncOptionPillGroup(el.optAspect, state.aspect, false);
   showToast(state.aspect === 'contain' ? 'Fit screen' : 'Zoom to fill', 1500);
  }

 const TRANSPORT_MODES = ['auto', 'hls', 'mse', 'classic'];
 const TRANSPORT_LABELS = {
   auto: 'Auto streaming (HLS \u2192 MSE \u2192 Classic)',
   hls: 'HLS segmented streaming',
   mse: 'MSE buffered streaming',
   classic: 'Classic streaming'
 };

 function updateTransportLabel() {
   syncOptionPillGroup(el.optTransport, transportPreference(), false);
  }

 function setTransport(mode) {
   if (isExt(state.playback)) return;
   const next = TRANSPORT_MODES.indexOf(mode) !== -1 ? mode : 'auto';
   if (transportPreference() === next) return;
   try { localStorage.setItem('litejelly_transport', next); } catch (err) { /* private mode */ }
   if (next !== 'classic' && transport && transport.resetFailures) {
    transport.resetFailures();
   }
   updateTransportLabel();
   showToast(TRANSPORT_LABELS[next] || 'Streaming updated', 2000);
   const plan = state.playback;
   if (plan && !plan.native_seek) startPlayback(plan, displayTime());
  }

 // Rescue switch for a device whose MediaSource misbehaves; Auto is the norm.
 function toggleTransport() {
   const idx = TRANSPORT_MODES.indexOf(transportPreference());
   setTransport(TRANSPORT_MODES[(idx + 1) % TRANSPORT_MODES.length]);
  }

 // --- Keyboard / D-pad -------------------------------------------------
 function isTypingTarget(target) {
   return !!target && (target.tagName === 'INPUT' ||
   target.tagName === 'SELECT' || target.tagName === 'TEXTAREA');
  }

 function handleKeyDown(event) {
   if (state.view === 'PLAYER') handlePlayerKeys(event);
   else handleLibraryKeys(event);
  }

 function handleLibraryKeys(event) {
   const active = document.activeElement;

   const back = event.key === 'Escape' || event.key === 'BrowserBack' ||
        event.keyCode === 10009 || event.keyCode === 461;
   if (authGateOpen()) {
   if (trapFocus(el.authGate, event)) return;
   if (back && state.authUser && !isTypingTarget(active)) { event.preventDefault(); closeAuthGate(true); }
   return;
  }
   if (userMenuOpen()) {
   const items = visibleUserMenuItems();
   const idx = items.indexOf(active);
   if (back) { event.preventDefault(); closeUserMenu(true); return; }
   if (event.key === 'Tab') { closeUserMenu(false); return; }
   if (event.key === 'ArrowDown' || event.key === 'Down') {
    event.preventDefault();
    if (items.length) items[(idx + 1) % items.length].focus();
    return;
   }
   if (event.key === 'ArrowUp' || event.key === 'Up') {
    event.preventDefault();
    if (items.length) items[(idx <= 0 ? items.length - 1 : idx - 1)].focus();
    return;
   }
   if (event.key === 'Home') { event.preventDefault(); if (items.length) items[0].focus(); return; }
   if (event.key === 'End') { event.preventDefault(); if (items.length) items[items.length - 1].focus(); return; }
  }
   if (themeModalOpen()) {
   if (trapFocus(el.themeModal, event)) return;
   if (back) { event.preventDefault(); closeThemeModal(); }
   return;
  }
   if (viewerPickerOpen()) {
   handleViewerPickerKeys(event);
   return;
  }
   if (identifyModalOpen()) {
   identify.handleKeys(event);
   return;
  }

   if (event.key === '/' && !isTypingTarget(active)) {
   event.preventDefault();
   el.searchInput.focus();
   el.searchInput.select();
   return;
  }

   // Back should step out of a series before it leaves the app.
   // 10009 (Tizen) and 461 (webOS) are the remote's Back button.
   const isBack = event.key === 'Escape' || event.key === 'Backspace' ||
         event.key === 'BrowserBack' ||
         event.keyCode === 10009 || event.keyCode === 461;
   if (isBack && !isTypingTarget(active)) {
   if (closeSeries()) {
    event.preventDefault();
    focusFirstCard();
    return;
   }
  }

   const arrows = ['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'];
   if (arrows.indexOf(event.key) === -1) return;
   if (isTypingTarget(active) && (event.key === 'ArrowLeft' || event.key === 'ArrowRight')) return;

   const targets = navigableTargets();
   if (!targets.length) return;

   const onTarget = !!active && targets.indexOf(active) !== -1;
   if (!onTarget) {
   if (event.key === 'ArrowDown') {
    event.preventDefault();
    targets[0].focus();
    targets[0].scrollIntoView({ block: 'nearest' });
   }
   return;
  }

   const next = nearestInDirection(active, targets, event.key);
   if (!next) {
   // Nothing above the top row except the search field.
   if (event.key === 'ArrowUp') {
    event.preventDefault();
    el.searchInput.focus();
   } else if (event.key === 'ArrowDown' && libraryView && libraryView.appendGridChunk && libraryView.appendGridChunk()) {
    const grown = navigableTargets();
    const after = nearestInDirection(active, grown, event.key);
    if (after) {
     event.preventDefault();
     after.focus();
     after.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
   }
   return;
  }

   event.preventDefault();
   next.focus();
   next.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }

   /* Spatial navigation.
   *
   * The home view mixes a hero, horizontal rails and a grid, so "move one
   * column" has no meaning. Picking the nearest thing in the direction
   * pressed works for all three, and keeps working when the layout changes.
   */
 function navigableTargets() {
   const nodes = $$('.card', el.library)
   .concat($$('.card-identify-btn', el.library))
   .concat($$('.episode-main', el.library))
   .concat($$('.episode-watch', el.library))
   .concat($$('.rail-more', el.library))
   .concat($$('.chip', el.seasonChips))
   .concat([el.heroPlay, el.heroBrowse, el.seriesPlay, el.seriesBack]);
   return nodes.filter(node => node && !node.classList.contains('hidden')
   && node.offsetParent !== null);
  }

 function nearestInDirection(from, targets, key) {
   const base = from.getBoundingClientRect();
   const fromX = base.left + base.width / 2;
   const fromY = base.top + base.height / 2;
   const horizontal = key === 'ArrowLeft' || key === 'ArrowRight';
   const sign = (key === 'ArrowLeft' || key === 'ArrowUp') ? -1 : 1;

   let best = null;
   let bestScore = Infinity;

   for (let i = 0; i < targets.length; i++) {
   const node = targets[i];
   if (node === from) continue;
   const rect = node.getBoundingClientRect();
   const dx = (rect.left + rect.width / 2) - fromX;
   const dy = (rect.top + rect.height / 2) - fromY;
   const along = horizontal ? dx : dy;
   const across = horizontal ? dy : dx;
   // Must actually lie in the direction pressed, by more than a rounding
   // error, or a card in the same row would count as being below it.
   if (along * sign < 6) continue;
   // Drifting sideways is worse than travelling further, so it costs more.
   const score = Math.abs(along) + Math.abs(across) * 3;
   if (score < bestScore) {
    bestScore = score;
    best = node;
   }
  }
   return best;
  }

 function handlePlayerKeys(event) {
   // 10009 (Tizen) and 461 (webOS) are the remote's Back button.
   const isBackKey = event.keyCode === 10009 || event.keyCode === 461;

   if (pausedIdleOpen()) {
   event.preventDefault();
   dismissPausedIdleOverlay();
   return;
  }

   if (searchPanelOpen()) {
   if (trapFocus(el.searchPanel, event)) return;
   if (event.key === 'Escape' || event.key === 'BrowserBack' || isBackKey ||
     (event.key === 'Backspace' && !isTypingTarget(event.target))) {
    event.preventDefault();
    closeSubtitleSearch(true);
   }
   return;
  }

   if (isTypingTarget(event.target) && event.target !== el.seekRange) return;

   if (menusOpen()) {
   const activeMenu = menus && menus.activeMenu ? menus.activeMenu() : null;
   if (trapFocus(activeMenu, event)) return;
   if (event.key === 'Escape' || event.key === 'Backspace' || isBackKey) {
    event.preventDefault();
    if (menus) menus.closeAll(true);
    return;
   }
   if (activeMenu && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) {
    const list = focusableWithin(activeMenu);
    if (list.length) {
     event.preventDefault();
     const idx = list.indexOf(document.activeElement);
     const dir = event.key === 'ArrowDown' ? 1 : -1;
     const nextIdx = idx === -1 ? (dir > 0 ? 0 : list.length - 1) : (idx + dir + list.length) % list.length;
     list[nextIdx].focus();
    }
    return;
   }
  }

   if (isBackKey) {
   event.preventDefault();
   exitPlayer();
   return;
  }

   let handled = true;
   switch (event.key) {
   case 'ArrowRight': seekBy(SEEK_SMALL); break;
   case 'ArrowLeft': seekBy(-SEEK_SMALL); break;
   case 'ArrowUp': nudgeVolume(VOLUME_STEP); break;
   case 'ArrowDown': nudgeVolume(-VOLUME_STEP); break;
   case ' ':
   case 'Enter':
   case 'k': togglePlayPause(); break;
   case 'f': toggleFullscreen(); break;
   case 'P': togglePip(); break;
   case 'm': applyVolume(el.video.muted || el.video.volume === 0 ? 1 : 0); break;
   case 'c': toggleSubtitleMenu(); break;
   case 'b': toggleAudioMenu(); break;
   case 'q': toggleQualityMenu(); break;
   case 'a': toggleTimingMenu(); break;
   case 'n': playSibling('next_id'); break;
   case 'p': playSibling('prev_id'); break;
   case 's': skipCurrentSegment(); break;
   case 'i': toggleStats(); break;
   case '[':
    setTiming('subtitle', Math.max(-TIMING_LIMIT, state.subtitleOffset - 100));
    showToast('Subtitles ' + formatDelay(state.subtitleOffset), 1400);
    break;
   case ']':
    setTiming('subtitle', Math.min(TIMING_LIMIT, state.subtitleOffset + 100));
    showToast('Subtitles ' + formatDelay(state.subtitleOffset), 1400);
    break;
   case '\\':
    setTiming('subtitle', 0);
    showToast('Subtitles 0 ms', 1400);
    break;
   case '+':
   case '=': nudgeVolume(VOLUME_STEP); break;
   case '-': nudgeVolume(-VOLUME_STEP); break;
   case 'Escape':
   case 'Backspace':
   case 'BrowserBack': exitPlayer(); break;
   default: handled = false;
  }

   if (handled) {
   event.preventDefault();
   showOSD();
  }
  }

 // --- Wiring
 function cacheElements() {
   el.serverName = $('#server-name');
   el.searchBox = $('#search-box');
   el.searchInput = $('#search-input');
   el.searchBadge = $('#search-badge');
   el.searchClear = $('#search-clear');
   el.activeFilterBar = $('#active-filter-bar');
   el.activeFilterSummary = $('#active-filter-summary');
   el.clearFiltersBtn = $('#clear-filters-btn');
   el.srAnnouncer = $('#sr-announcer');
   el.mediaCount = $('#media-count');
   el.viewerBtn = $('#viewer-btn');
   el.userMenuWrap = $('#user-menu-wrap');
   el.accountBtn = $('#account-btn');
   el.userMenu = $('#user-menu');
   el.userMenuName = $('#user-menu-name');
   el.userMenuSub = $('#user-menu-sub');
   el.menuTheme = $('#menu-theme');
   el.menuThemeTag = $('#menu-theme-tag');
   el.menuUserSettings = $('#menu-user-settings');
   el.menuAdmin = $('#menu-admin');
   el.menuSwitchUser = $('#menu-switch-user');
   el.menuLogoutDivider = $('#menu-logout-divider');
   el.menuLogout = $('#menu-logout');
   el.themeModal = $('#theme-modal');
   el.authGate = $('#auth-gate');
   el.authBackLibrary = $('#auth-back-library');
   el.authProfilesView = $('#auth-profiles-view');
   el.authAccountGrid = $('#auth-account-grid');
   el.authAddAccount = $('#auth-add-account');
   el.authLinkTv = $('#auth-link-tv');
   el.authLogoutAll = $('#auth-logout-all');
   el.authSigninView = $('#auth-signin-view');
   el.authShowProfiles = $('#auth-show-profiles');
   el.authNoUsersNote = $('#auth-no-users-note');
   el.authLoginForm = $('#auth-login-form');
   el.authUsername = $('#auth-username');
   el.authPassword = $('#auth-password');
   el.authPasswordToggle = $('#auth-password-toggle');
   el.authQcToggle = $('#auth-qc-toggle');
   el.authSigninCard = $('.auth-signin-card');
   el.authGateFooter = $('#auth-gate-footer');
   el.authError = $('#auth-error');
   el.authSubmit = $('#auth-submit');
   el.authQcBox = $('#auth-qc-box');
   el.authQcQr = $('#auth-qc-qr');
   el.authQcCode = $('#auth-qc-code');
   el.authQcStatus = $('#auth-qc-status');
   el.authQcRefresh = $('#auth-qc-refresh');
   el.viewerPicker = $('#viewer-picker');
   el.viewerList = $('#viewer-list');
   el.identifyModal = $('#identify-modal');
   el.identifySub = $('#identify-modal-sub');
   el.identifyClose = $('#identify-close');
   el.identifyKindGroup = $('#identify-kind-group');
   el.identifyScopeRow = $('#identify-scope-row');
   el.identifyScopeGroup = $('#identify-scope-group');
   el.identifySearchForm = $('#identify-search-form');
   el.identifyQuery = $('#identify-query');
   el.identifySearchBtn = $('#identify-search-btn');
   el.identifySearchStatus = $('#identify-search-status');
   el.identifyResults = $('#identify-results');
   el.identifyTitle = $('#identify-title');
   el.identifyYear = $('#identify-year');
   el.identifyCancel = $('#identify-cancel');
   el.identifySave = $('#identify-save');
   el.library = $('#library');
   el.libraryHeader = $('.library-header');
   el.mainNav = $('#main-nav');
   el.brandHome = $('#brand-home');
   el.grid = $('#video-grid');
   el.sectionTitle = $('#section-title');
   el.sectionSubtitle = $('#section-subtitle');
   el.seriesPlot = $('#series-plot');
   el.seriesBack = $('#series-back');
   el.categoryChips = $('#category-chips');
   el.watchChips = $('#watch-chips');
   el.genreControl = $('#genre-control');
   el.genreSelect = $('#genre-select');
   el.seasonChips = $('#season-chips');
   el.seriesHero = $('#series-hero');
   el.seriesBackdrop = $('#series-backdrop');
   el.seriesPoster = $('.series-poster');
   el.seriesPosterImg = $('#series-poster-img');
   el.seriesTitle = $('#series-title');
   el.seriesMeta = $('#series-meta');
   el.seriesSummary = $('#series-summary');
   el.seriesPlay = $('#series-play');
   el.seriesTrackerBtn = $('#series-tracker-btn');
   el.seriesMoreBtn = $('#series-more-btn');
   el.episodeSection = $('#episode-list-section');
   el.seasonEpisodeCount = $('#season-episode-count');
   el.episodeList = $('#episode-list');
   el.castSection = $('#cast-section');
   el.castRow = $('#cast-row');
   el.loading = $('#loading');
   el.emptyState = $('#empty-state');
   el.emptyTitle = $('#empty-title');
   el.emptyHint = $('#empty-hint');
   el.continueSection = $('#continue-section');
   el.continueRow = $('#continue-row');
   el.rails = $('#rails');
   el.hero = $('#hero');
   el.heroImage = $('#hero-image');
   el.heroPoster = $('.hero-poster');
   el.heroPosterImg = $('#hero-poster-img');
   el.heroTitle = $('#hero-title');
   el.heroMeta = $('#hero-meta');
   el.heroPlot = $('#hero-plot');
   el.heroPlay = $('#hero-play');
   el.heroBrowse = $('#hero-browse');
   el.sortSelect = $('#sort-select');
   el.player = $('#player');
   el.video = $('#video-player');
   el.subtitleLayer = $('#subtitle-layer');
   el.subtitleStage = $('#subtitle-stage');
   el.buffering = $('#buffering');
   el.pausedIdleOverlay = $('#paused-idle-overlay');
   el.pausedIdleTitle = $('#paused-idle-title');
   el.pausedIdleEpCode = $('#paused-idle-ep-code');
   el.pausedIdleEp = $('#paused-idle-ep');
   el.pausedIdlePlot = $('#paused-idle-plot');
   el.osd = $('#osd');
   el.osdSub = $('#osd-sub');
   el.osdTitle = $('#osd-title');
   el.osdBadge = $('#osd-badge');
   el.progressWrap = $('#progress-container');
   el.scrubPreview = $('#scrub-preview');
   el.scrubThumb = $('#scrub-thumb');
   el.scrubTime = $('#scrub-time');
   el.progressFill = $('#progress-fill');
   el.progressBuffered = $('#progress-buffered');
   el.segmentMarkers = $('#segment-markers');
   el.seekRange = $('#seek-range');
   el.currentTime = $('#current-time');
   el.totalTime = $('#total-time');
   el.btnSubtitles = $('#btn-subtitles');
   el.subtitleMenu = $('#subtitle-menu');
   el.subtitleFile = $('#subtitle-file');
   el.searchPanel = $('#search-panel');
   el.searchTitle = $('#search-title');
   el.searchQuery = $('#search-query');
   el.searchLanguage = $('#search-language');
   el.searchStatus = $('#search-status');
   el.searchResults = $('#search-results');
   el.btnAudio = $('#btn-audio');
   el.audioLabel = $('#audio-label');
   el.audioMenu = $('#audio-menu');
   el.subtitleLabel = $('#subtitle-label');
   el.btnServer = $('#btn-server');
   el.serverMenu = $('#server-menu');
   el.serverLabel = $('#server-label');
   el.btnQuality = $('#btn-quality');
   el.qualityMenu = $('#quality-menu');
   el.qualityLabel = $('#quality-label');
   el.btnTiming = $('#btn-timing');
   el.timingMenu = $('#timing-menu');
   el.optionsMenu = $('#options-menu');
   el.btnOptions = $('#btn-options');
   el.timingSummary = $('#timing-summary');
   el.btnMute = $('#btn-mute');
   el.volumeRange = $('#volume-range');
   el.optSpeed = $('#opt-speed');
   el.optAspect = $('#opt-aspect');
   el.optLevel = $('#opt-level');
   el.optTransport = $('#opt-transport');
   el.ljTooltip = $('#lj-tooltip');
   el.btnStats = $('#btn-stats');
   el.playerStats = $('#player-stats');
   el.statsVerdict = $('#stats-verdict');
   el.statsHint = $('#stats-hint');
   el.statsGrid = $('#stats-grid');
   el.btnPrevEpisode = $('#btn-prev-episode');
   el.btnNextEpisode = $('#btn-next-episode');
   el.skipSegment = $('#skip-segment');
   el.skipSegmentLabel = $('#skip-segment-label');
   el.upNext = $('#up-next');
   el.upNextPlay = $('#up-next-play');
   el.upNextPlayLabel = $('#up-next-play-label');
   el.toast = $('#toast');
   cardTemplate = $('#card-template');
  }

 function glidePill(container, activeEl, instant) {
   const sh = ljShell();
   if (sh) sh.glidePill(container, activeEl, instant);
  }

 function syncOptionPillGroup(group, value, instant) {
   if (!group) return;
   let activeBtn = null;
   $$('.opt-pill', group).forEach(btn => {
   const on = btn.dataset.value === String(value);
   btn.classList.toggle('active', on);
   btn.setAttribute('aria-checked', on ? 'true' : 'false');
   if (on) activeBtn = btn;
   });
   if (activeBtn && !el.optionsMenu.classList.contains('hidden')) {
    glidePill(group, activeBtn, !!instant);
   }
  }

 function syncOptionsMenu(instant) {
   syncExtOptionRows(state.playback);
   syncOptionPillGroup(el.optSpeed, String(SPEEDS[state.speedIndex] || 1), instant);
   syncOptionPillGroup(el.optAspect, state.aspect || 'contain', instant);
   syncOptionPillGroup(el.optLevel, state.audioLevel || 'off', instant);
   syncOptionPillGroup(el.optTransport, transportPreference(), instant);
  }

 function bindOptionGroup(group, handler) {
   if (!group) return;
   $$('.opt-pill', group).forEach(btn => {
   btn.addEventListener('click', () => handler(btn.dataset.value));
   });
  }

 let tooltipTimer = null;
 let tooltipTarget = null;
 let suppressFocusTooltip = false;
 const TOOLTIP_DELAY_MS = 350;

 function hideTooltip() {
   clearTimeout(tooltipTimer);
   tooltipTimer = null;
   tooltipTarget = null;
   if (!el.ljTooltip) return;
   el.ljTooltip.classList.remove('is-visible');
   el.ljTooltip.classList.add('hidden');
   el.ljTooltip.setAttribute('aria-hidden', 'true');
  }

 function positionTooltip(anchor) {
   const tip = el.ljTooltip;
   if (!tip || !anchor) return;
   const rect = anchor.getBoundingClientRect();
   const tipRect = tip.getBoundingClientRect();
   const pad = 8;
   let left = rect.left + rect.width / 2 - tipRect.width / 2;
   left = Math.max(pad, Math.min(left, window.innerWidth - tipRect.width - pad));
   let top = rect.top - tipRect.height - pad;
   if (top < pad) top = rect.bottom + pad;
   tip.style.left = Math.round(left) + 'px';
   tip.style.top = Math.round(top) + 'px';
  }

 function scheduleTooltip(anchor) {
   const desc = anchor && anchor.dataset ? anchor.dataset.desc : '';
   if (!desc || !el.ljTooltip) { hideTooltip(); return; }
   if (tooltipTarget === anchor) return;
   hideTooltip();
   tooltipTarget = anchor;
   tooltipTimer = setTimeout(() => {
    if (!tooltipTarget || !document.contains(tooltipTarget) || !el.ljTooltip) return;
    if (el.optionsMenu && el.optionsMenu.classList.contains('hidden')) { hideTooltip(); return; }
    el.ljTooltip.replaceChildren();
    el.ljTooltip.appendChild(document.createTextNode(desc));
    const key = anchor.dataset.key;
    if (key) {
     const kbd = document.createElement('span');
     kbd.className = 'lj-tooltip-key';
     kbd.textContent = key;
     el.ljTooltip.appendChild(kbd);
    }
    el.ljTooltip.classList.remove('hidden');
    el.ljTooltip.setAttribute('aria-hidden', 'false');
    positionTooltip(anchor);
    requestAnimationFrame(() => {
     if (tooltipTarget === anchor && el.ljTooltip) el.ljTooltip.classList.add('is-visible');
    });
   }, TOOLTIP_DELAY_MS);
  }

 function isFocusVisible(node) {
   if (!node || typeof node.matches !== 'function') return true;
   try { return node.matches(':focus-visible'); } catch (err) { return true; }
  }

 function bindOptionsInfo() {
   if (!el.optionsMenu || !el.ljTooltip) return;
   const findTarget = node => (node && node.closest ? node.closest('[data-desc]') : null);
   el.optionsMenu.addEventListener('mouseover', event => {
    suppressFocusTooltip = false;
    const src = findTarget(event.target);
    if (src) scheduleTooltip(src);
    else hideTooltip();
   });
   el.optionsMenu.addEventListener('mouseout', event => {
    const next = findTarget(event.relatedTarget);
    if (!next || !el.optionsMenu.contains(next)) hideTooltip();
   });
   el.optionsMenu.addEventListener('focusin', event => {
    if (suppressFocusTooltip) return;
    const src = findTarget(event.target);
    if (src && isFocusVisible(src)) scheduleTooltip(src);
   });
   el.optionsMenu.addEventListener('focusout', event => {
    const next = findTarget(event.relatedTarget);
    if (!next || !el.optionsMenu.contains(next)) hideTooltip();
   });
   el.optionsMenu.addEventListener('click', hideTooltip);
   el.optionsMenu.addEventListener('scroll', hideTooltip, { passive: true });
   el.optionsMenu.addEventListener('keydown', event => {
    suppressFocusTooltip = false;
    if (event.key === 'Escape') hideTooltip();
   });
  }

 function refreshPillGliders(instant) {
   const snap = instant !== false;
   if (el.mainNav) glidePill(el.mainNav, $('.nav-link.active', el.mainNav), snap);
   if (el.categoryChips) glidePill(el.categoryChips, $('.chip.active', el.categoryChips), snap);
   if (el.watchChips) glidePill(el.watchChips, $('.chip.active', el.watchChips), snap);
   if (el.seasonChips) glidePill(el.seasonChips, $('.chip.active', el.seasonChips), snap);
   if (el.identifyKindGroup) glidePill(el.identifyKindGroup, $('.chip.active', el.identifyKindGroup), snap);
   if (el.identifyScopeGroup) glidePill(el.identifyScopeGroup, $('.chip.active', el.identifyScopeGroup), snap);
  }

 function syncChipGroup(group, key) {
   if (!group) return;
   let activeChip = null;
   $$('.chip', group).forEach(chip => {
   const on = chip.dataset[key] === state[key];
   chip.classList.toggle('active', on);
   chip.setAttribute('aria-pressed', on ? 'true' : 'false');
   if (on) activeChip = chip;
   });
   glidePill(group, activeChip);
  }

 function bindChipGroup(group, key) {
   if (!group) return;
   $$('.chip', group).forEach(chip => {
   chip.addEventListener('click', () => {
    state[key] = chip.dataset[key];
    syncChipGroup(group, key);
    if (key === 'category' && state.seriesId) closeSeries(true);
    applyFilters();
    syncUrl('replace');
   });
   });
  }

 // --- Viewer Identify Modal (identify.js loads on first use)
 let identify = null;
 const identifyModalOpen = () => !!identify && identify.isOpen();
 function openIdentifyModal(videoId, triggerEl) {
   if (identify) return identify.open(videoId, triggerEl);
   const s = document.createElement('script'); s.src = '/static/identify.js';
   s.onload = () => {
    identify = window.LiteJelly.createIdentify({ state, el, $, $$, API, getJSON, postJSON, showToast, loadLibrary, glidePill, trapFocus, isTypingTarget, focusFirstCard });
    identify.open(videoId, triggerEl);
   };
   document.head.appendChild(s);
  }

 function bindLibraryEvents() {
   const onCardActivate = event => {
   const identifyBtn = event.target.closest('.card-identify-btn');
   if (identifyBtn) {
    openIdentifyModal(identifyBtn.dataset.id, identifyBtn);
    return;
   }
   const card = event.target.closest('.card');
   if (!card) return;
   if (card.dataset.extHref) {
    window.location.href = card.dataset.extHref;
    return;
   }
   if (card.dataset.extSeriesHref) {
    if (event.target.closest('.card-title')) {
     window.location.href = card.dataset.extSeriesHref;
     return;
    }
    state.returnUrl = card.dataset.extSeriesHref;
    openVideo(card.dataset.id);
    return;
   }
   if (card.dataset.seriesId) {
    openSeries(card.dataset.seriesId);
    return;
   }
   if (!card.dataset.id) return;
   if (event.target.closest('#continue-row')) {
    if (event.target.closest('.card-title') && card.dataset.continueSeriesId) {
     openSeries(card.dataset.continueSeriesId);
     return;
    }
    openVideo(card.dataset.id);
    return;
   }
   let match = null;
   for (let i = 0; i < state.videos.length; i++) {
    if (state.videos[i].id === card.dataset.id) {
     match = state.videos[i];
     break;
    }
   }
   if (match && match.category === 'movies') openMovie(match.id);
   else openVideo(card.dataset.id);
   };
   el.grid.addEventListener('click', onCardActivate);
   el.continueRow.addEventListener('click', onCardActivate);
   el.rails.addEventListener('click', onCardActivate);

   el.seriesBack.addEventListener('click', () => {
   closeSeries();
   focusFirstCard();
   });

   el.brandHome.addEventListener('click', () => selectCategory('all'));
   // Without cross-document view transitions, slide the pill and fade before leaving.
   const extLink = $('#nav-extensions');
   if (extLink && !('onpagereveal' in window)) {
    extLink.addEventListener('click', event => {
     if (event.ctrlKey || event.metaKey || event.shiftKey) return;
     event.preventDefault();
     $$('.nav-link.active', el.mainNav).forEach(link => link.classList.remove('active'));
     extLink.classList.add('active');
     glidePill(el.mainNav, extLink);
     document.body.classList.add('is-leaving');
     setTimeout(() => { window.location.href = extLink.href; }, 180);
    });
    window.addEventListener('pageshow', event => {
     if (!event.persisted) return;
     document.body.classList.remove('is-leaving');
     extLink.classList.remove('active');
     if (libraryView) libraryView.renderCategoryChips();
    });
   }

   const runSearch = debounce(() => {
   state.query = el.searchInput.value.trim();
   // A search spans the whole library, not the series or film being browsed.
   if (state.query && (state.seriesId || state.detailId)) closeSeries(true);
   applyFilters();
   syncUrl('replace');
   }, 180);
   el.searchInput.addEventListener('input', event => {
   const val = event.target.value.trim();
   if (el.searchClear) el.searchClear.classList.toggle('hidden', !val);
   if (el.searchBox && el.searchBadge) {
    if (val) {
     el.searchBox.classList.add('has-search', 'is-busy');
     el.searchBadge.textContent = '...';
     el.searchBadge.classList.remove('hidden');
    } else {
     el.searchBox.classList.remove('has-search', 'is-busy');
     el.searchBadge.textContent = '';
     el.searchBadge.classList.add('hidden');
    }
   }
   runSearch();
   });
   if (el.searchClear) {
   el.searchClear.addEventListener('click', () => {
    el.searchInput.value = '';
    state.query = '';
    applyFilters();
    syncUrl('replace');
    el.searchInput.focus();
   });
   }
   if (el.clearFiltersBtn) {
   el.clearFiltersBtn.addEventListener('click', () => {
    state.query = '';
    if (el.searchInput) el.searchInput.value = '';
    state.watch = 'all';
    state.genre = 'all';
    if (el.genreSelect) el.genreSelect.value = 'all';
    syncChipGroup(el.watchChips, 'watch');
    applyFilters();
    syncUrl('replace');
    announce('Filters cleared');
   });
   }

   el.sortSelect.addEventListener('change', event => {
   state.sort = event.target.value;
   applyFilters();
   syncUrl('replace');
   });

   bindChipGroup(el.watchChips, 'watch');
   el.genreSelect.addEventListener('change', event => {
   state.genre = event.target.value;
   applyFilters();
   syncUrl('replace');
   });
   $$('.nav-link', el.mainNav).forEach(link => {
   if (!link.dataset.category) return;
   link.addEventListener('click', () => selectCategory(link.dataset.category));
   });

   $('#rescan-btn').addEventListener('click', async () => {
   showToast('Rescanning library...');
   try {
    await postJSON(API.rescan, {});
    setTimeout(async () => {
     await loadLibrary({ silent: true });
     announce('Library rescan complete: ' + state.videos.length + ' items');
    }, 1500);
   } catch (err) {
    showToast('Rescan failed', 3000);
   }
   });

   el.viewerBtn.addEventListener('click', openViewerPicker);
   if (el.accountBtn) {
   el.accountBtn.addEventListener('click', () => {
    if (userMenuOpen()) closeUserMenu(false);
    else openUserMenu(false);
   });
   el.accountBtn.addEventListener('keydown', event => {
    if (event.key === 'ArrowDown' || event.key === 'Down') {
     event.preventDefault();
     openUserMenu(true);
    }
   });
  }
   document.addEventListener('click', event => {
   if (userMenuOpen() && el.userMenuWrap && !el.userMenuWrap.contains(event.target)) {
    closeUserMenu(false);
   }
  });
   if (el.authBackLibrary) el.authBackLibrary.addEventListener('click', () => closeAuthGate(true));
   if (el.authAddAccount) el.authAddAccount.addEventListener('click', () => setAuthView('signin'));
   if (el.authShowProfiles) el.authShowProfiles.addEventListener('click', () => setAuthView('profiles'));
   if (el.menuTheme) {
   el.menuTheme.addEventListener('click', () => {
    closeUserMenu(false);
    openThemeModal();
   });
  }
   if (el.menuSwitchUser) {
   el.menuSwitchUser.addEventListener('click', () => {
    closeUserMenu(false);
    if (state.authUser) openAuthGate('profiles');
    else if (state.viewers.length > 1) openViewerPicker();
    else openAuthGate('signin');
   });
  }
   if (el.menuLogout) {
   el.menuLogout.addEventListener('click', () => {
    closeUserMenu(false);
    signOutViewer();
   });
  }
   if (el.authLogoutAll) el.authLogoutAll.addEventListener('click', signOutAllAccounts);
   if (el.authLoginForm) el.authLoginForm.addEventListener('submit', submitAuthLogin);
   if (el.authQcRefresh) el.authQcRefresh.addEventListener('click', refreshQuickConnect);
   if (el.authPasswordToggle && el.authPassword) {
    el.authPasswordToggle.addEventListener('click', () => {
     const show = el.authPassword.type === 'password';
     el.authPassword.type = show ? 'text' : 'password';
     el.authPasswordToggle.setAttribute('aria-pressed', show ? 'true' : 'false');
     el.authPasswordToggle.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
    });
   }
   function toggleAuthQc(open) {
    if (!el.authQcBox) return;
    const next = typeof open === 'boolean' ? open : !el.authQcBox.classList.contains('is-open');
    el.authQcBox.classList.toggle('is-open', next);
    if (el.authSigninCard) el.authSigninCard.classList.toggle('has-qc', next);
    if (next) refreshQuickConnect();
    else stopQuickConnect();
   }
   if (el.authQcToggle) el.authQcToggle.addEventListener('click', () => toggleAuthQc());
   if (el.authLinkTv) {
    el.authLinkTv.addEventListener('click', () => {
     setAuthView('signin');
     toggleAuthQc(true);
    });
   }

  }

 function bindPlayerEvents() {
   const video = el.video;

   $('#player-back-btn').addEventListener('click', () => exitPlayer());
   el.btnPrevEpisode.addEventListener('click', () => playSibling('prev_id'));
   el.btnNextEpisode.addEventListener('click', () => playSibling('next_id'));
   el.skipSegment.addEventListener('click', skipCurrentSegment);
   el.upNextPlay.addEventListener('click', () => playUpNext());
   $('#player-fs-btn').addEventListener('click', toggleFullscreen);
   if ($('#player-pip-btn')) {
    $('#player-pip-btn').addEventListener('click', togglePip);
    syncPipButton();
    video.addEventListener('enterpictureinpicture', syncPipButton);
    video.addEventListener('leavepictureinpicture', syncPipButton);
    video.addEventListener('webkitpresentationmodechanged', syncPipButton);
   }
   $('#btn-play-pause').addEventListener('click', togglePlayPause);
   $('#btn-rewind').addEventListener('click', () => seekBy(-SEEK_SMALL));
   $('#btn-forward').addEventListener('click', () => seekBy(SEEK_SMALL));
   bindOptionGroup(el.optSpeed, setSpeed);
   bindOptionGroup(el.optAspect, setAspect);
   bindOptionGroup(el.optLevel, setLevel);
   bindOptionGroup(el.optTransport, setTransport);
   bindOptionsInfo();
   el.btnStats.addEventListener('click', () => {
   toggleStats();
   closeOptionsMenu();
   });
   $('#stats-close').addEventListener('click', () => {
   if (playerStats) playerStats.setOpen(false);
   });
   el.btnMute.addEventListener('click', () =>
   applyVolume(video.muted || video.volume === 0 ? 1 : 0));
   el.volumeRange.addEventListener('input', event => applyVolume(event.target.value / 100));

   el.btnSubtitles.addEventListener('click', event => {
   event.stopPropagation();
   toggleSubtitleMenu();
   });
   el.btnOptions.addEventListener('click', event => {
   event.stopPropagation();
   toggleOptionsMenu();
   });
   el.subtitleMenu.addEventListener('click', event => {
   const item = event.target.closest('.popup-item, .popup-reset');
   if (!item) return;
   if (item.dataset.role === 'reset') resetSubtitlePref();
   else if (item.dataset.role === 'upload') pickSubtitleFile();
   else if (item.dataset.role === 'search') openSubtitleSearch();
   else selectSubtitle(item.dataset.trackId);
   });
   el.subtitleFile.addEventListener('change', onSubtitleFileChosen);

   $('#search-close').addEventListener('click', () => closeSubtitleSearch(true));
   $('#search-go').addEventListener('click', runSubtitleSearch);
   el.searchLanguage.addEventListener('change', runSubtitleSearch);
   el.searchQuery.addEventListener('keydown', event => {
   if (event.key === 'Enter') { event.preventDefault(); runSubtitleSearch(); }
   });
   el.searchResults.addEventListener('click', event => {
   const row = event.target.closest('.search-result');
   if (row) fetchSubtitle(row.dataset.fileId, row.dataset.language);
   });

   el.btnAudio.addEventListener('click', event => {
   event.stopPropagation();
   toggleAudioMenu();
   });
   el.audioMenu.addEventListener('click', event => {
   const item = event.target.closest('.popup-item, .popup-reset');
   if (!item) return;
   if (item.dataset.role === 'reset') resetAudioPref();
   else selectAudio(parseInt(item.dataset.audioIndex, 10));
   });

   if (el.btnServer) {
    el.btnServer.addEventListener('click', e => { e.stopPropagation(); if (menus) menus.toggle('server'); });
    el.serverMenu.addEventListener('click', e => { if (extCtrl) extCtrl.handleServerClick(e); });
   }

   el.btnQuality.addEventListener('click', event => {
   event.stopPropagation();
   toggleQualityMenu();
   });
   el.qualityMenu.addEventListener('click', event => {
   const item = event.target.closest('.popup-item');
   if (item) selectQuality(item.dataset.qualityId, item.dataset.hlsLevel);
   });

   el.btnTiming.addEventListener('click', event => {
   event.stopPropagation();
   toggleTimingMenu();
   });
   el.timingMenu.addEventListener('click', event => {
   const row = event.target.closest('.timing-row');
   if (!row) return;
   const kind = row.dataset.track;
   const button = event.target.closest('button');
   if (!button) return;
   if (button.classList.contains('timing-step')) cycleTimingStep(kind);
   else if (button.classList.contains('timing-reset')) setTiming(kind, 0);
   else if (button.dataset.delta) nudgeTiming(kind, parseInt(button.dataset.delta, 10));
   });

   $('#player-touch-area').addEventListener('click', () => {
   if (pausedIdleOpen()) {
    dismissPausedIdleOverlay();
    return;
   }
   if (menusOpen()) {
    closeMenus();
    return;
   }
   if (el.osd.classList.contains('hidden')) {
    showOSD();
   } else if (state.profile === 'phone') {
    hideOSD();
   } else {
    togglePlayPause();
    showOSD();
   }
   });
   if (el.pausedIdleOverlay) {
   el.pausedIdleOverlay.addEventListener('click', event => {
    event.stopPropagation();
    dismissPausedIdleOverlay();
   });
  }

   // Ignore synthetic mouse events emitted by touch taps so a single tap
   // doesn't show the OSD on mousemove and immediately hide it on click.
   let lastTouchAt = 0;
   function markPlayerTouch() { lastTouchAt = Date.now(); }
   function isTouchMouseEvent(event) {
    if (event && event.sourceCapabilities && event.sourceCapabilities.firesTouchEvents) return true;
    return lastTouchAt > 0 && Date.now() - lastTouchAt < 800;
   }
   el.player.addEventListener('touchstart', markPlayerTouch, { passive: true });
   el.player.addEventListener('pointerdown', event => {
    if (event.pointerType === 'touch') markPlayerTouch();
   }, { passive: true });

   // The hidden OSD has pointer-events disabled, so listen on the container.
   el.player.addEventListener('mousemove', event => {
   if (isTouchMouseEvent(event)) return;
   const now = Date.now();
   if (pausedIdleOpen()) {
    state.lastPointerMove = now;
    dismissPausedIdleOverlay();
    return;
   }
   if (!el.osd.classList.contains('hidden') && now - state.lastPointerMove < 120) return;
   state.lastPointerMove = now;
   showOSD();
   });
   el.player.addEventListener('mouseleave', event => {
   if (isTouchMouseEvent(event)) return;
   if (!el.video.paused && !menusOpen()) hideOSD();
   });
   el.player.addEventListener('selectstart', event => {
    const t = event.target;
    if (t && t.closest && t.closest('#player-stats, input, textarea')) return;
    event.preventDefault();
   });
   el.player.addEventListener('dblclick', event => {
   if (event.target.closest('.osd-bottom, .osd-top, .popup-menu')) return;
   toggleFullscreen();
   });

   el.seekRange.addEventListener('pointerdown', () => {
   state.scrubbing = true;
   resetSeekBurst();
   showOSD(true);
   });
   el.seekRange.addEventListener('input', () => {
   const duration = displayDuration();
   if (!duration) return;
   state.scrubbing = true;
   renderProgress((el.seekRange.value / 1000) * duration, duration, true);
   });
   const commitScrub = () => {
   if (!state.scrubbing) return;
   const duration = displayDuration();
   state.scrubbing = false;
   if (duration) seekTo((el.seekRange.value / 1000) * duration);
   hideScrubPreview();
   showOSD();
   };
   el.seekRange.addEventListener('change', commitScrub);
   el.seekRange.addEventListener('pointerup', commitScrub);

   // Where the cursor is pointing, so a click can be aimed before it is made.
   el.progressWrap.addEventListener('mousemove', event => {
   showScrubPreview(event.clientX);
   });
   el.progressWrap.addEventListener('mouseleave', () => {
   if (!state.scrubbing) hideScrubPreview();
   });
   el.seekRange.addEventListener('pointermove', event => {
   if (state.scrubbing) showScrubPreview(event.clientX);
   });

   video.addEventListener('timeupdate', () => {
   updateOSD();
   saveProgress(false);
   });
   // The new pipe is now the one that knows the time. Clearing this on a
   // timeupdate instead would fire while the OLD source is still playing at
   // the target, which drops the guard before the teardown it exists for.
   video.addEventListener('loadedmetadata', () => {
     if (SPEEDS[state.speedIndex] && SPEEDS[state.speedIndex] !== 1) {
       video.playbackRate = SPEEDS[state.speedIndex];
     }
   placeSubtitleLayer();
   });
   video.addEventListener('progress', updateOSD);
   video.addEventListener('durationchange', () => {
   if (state.playback) {
     const prev = parseFloat(el.segmentMarkers && el.segmentMarkers.dataset.duration) || 0;
     const next = isExt(state.playback) && isFinite(video.duration) && video.duration > 0
       ? video.duration : displayDuration();
     if (next > 0 && Math.abs(next - prev) > 0.5) renderSegmentMarkers(state.playback);
   }
   updateOSD();
   });
   video.addEventListener('waiting', () => {
   el.buffering.classList.remove('hidden');
   if (transport && transport.markStall) transport.markStall();
   if (playerStats) playerStats.markWaiting();
   watchStall();
   });
   video.addEventListener('stalled', () => {
   if (transport && transport.markStall) transport.markStall();
   if (playerStats) playerStats.markStalled();
   });
   video.addEventListener('seeking', () => el.buffering.classList.remove('hidden'));
   video.addEventListener('canplay', () => el.buffering.classList.add('hidden'));
   video.addEventListener('playing', () => {
   el.buffering.classList.add('hidden');
   if (transport && transport.onPlaying) transport.onPlaying();
   else if (subtitles && subtitles.realign) subtitles.realign();
   if (playerStats) playerStats.markStarted();
   });

   video.addEventListener('play', () => {
   state.autoplayBlocked = false;
   hidePausedIdleOverlay();
   syncPlayPauseIcon();
   acquireWakeLock();
   });

   video.addEventListener('pause', () => {
   syncPlayPauseIcon();
   // The centred transport already shows the state, so keep it on screen.
   if (state.playback) {
    showOSD(true);
    schedulePausedIdle();
   }
   saveProgress(true);
   releaseWakeLock();
   });

   video.addEventListener('ended', () => {
   if (!state.playback || video.error) return;
   if (transport && transport.handleEarlyEnd(state.playback)) return;
   const duration = displayDuration();
   const endedAt = displayTime();
   if (!isFinite(duration) || duration <= 0 || endedAt <= 0 || endedAt < duration - 5) return;
   const id = state.playback.id;
   const nextId = state.playback.next_id;
   postJSON(API.progress, viewerPayload({ id: id, position: 0, duration: duration,
                      finished: true }))
    .catch(() => {});
   state.progress[id] = {
    video_id: id, position: 0, duration: duration,
    finished: true, updated_at: Date.now() / 1000
   };

   const following = nextId && (state.videos.find(item => item.id === nextId) || state.playback.is_extension);
   if (following && !state.upNextDismissed) {
    playUpNext(nextId);
    return;
   }
   cancelUpNext();
   showToast('Playback finished', 2500);
   exitPlayer();
   });

   video.addEventListener('error', () => {
   el.buffering.classList.add('hidden');
   if (!video.error || !state.playback) return;
   if (transport && transport.handleError(video.error.code)) return;
   if (state.ffmpegAvailable && state.playback.mode === 'direct' && !state.playback.is_extension
       && (video.error.code === 3 || video.error.code === 4)
       && (!transport || transport.claimCompatRetry(state.playback.id))) {
    showToast('Switching to compatible video mode\u2026', 3000);
    restartStream({ compat: 1 }, displayTime()).catch(() => {});
    return;
   }
   const messages = {
    1: 'Playback aborted.',
    2: 'Network error while streaming.',
    3: 'This file could not be decoded.',
    4: state.ffmpegAvailable
     ? 'This format is not supported by your browser.'
     : 'Unsupported format. Put ffmpeg next to server.py to enable transcoding.'
   };
   const message = messages[video.error.code] || 'Playback error';
   if (playerStats) playerStats.markError(message);
   showToast(message, 5000);
   });

   document.addEventListener('click', event => {
   if (menusOpen() && (!menus || !menus.containsTarget(event.target))) {
    closeMenus();
   }
   });
  }

 function getSubtitleDiagnostics(nowSec) {
   return (subtitles && subtitles.getDiagnostics) ? subtitles.getDiagnostics(nowSec) : null;
  }

 // The stats overlay is diagnostics-only, so its code loads on first use.
 function loadStats(then) {
   const s = document.createElement('script'); s.src = '/static/player-stats.js';
   s.onload = () => {
    playerStats = window.LiteJelly.createPlayerStats({ el, state, transport, $, displayTime, displayDuration, formatTime, showToast, getSubtitleDiagnostics });
    if (then) then(); else playerStats.syncVisibility();
   };
   document.head.appendChild(s);
  }
 function toggleStats() {
   if (playerStats) playerStats.toggle(); else loadStats(() => playerStats.toggle());
  }

 let extHomeView = null;
 function extHome(rails) {
   if (extHomeView) return extHomeView.render(rails);
   if (extHomeView === false) return;
   extHomeView = false;
   const s = document.createElement('script');
   s.src = '/static/ext-home.js';
   s.onload = () => {
    extHomeView = window.LiteJelly.createExtHome({ cardTemplate, getJSON, withViewer, formatTime,
     setExternal: items => libraryView.setExternal(items) });
    extHomeView.render(el.rails);
   };
   document.head.appendChild(s);
  }

 function initModules() {
   libraryView = window.LiteJelly.createLibraryView({
   state: state,
   el: el,
   cardTemplate: cardTemplate,
   $: $,
   $$: $$,
   api: API,
   minResume: MIN_RESUME,
   getJSON: getJSON,
   postJSON: postJSON,
   withViewer: withViewer,
   viewerPayload: viewerPayload,
   formatDate: formatDate,
   formatTime: formatTime,
   showToast: showToast,
   announce: announce,
    openVideo: openVideo,
   openTrackers: openTrackersModal,
   openIdentify: openIdentifyModal,
   autoTrackerSync: autoTrackerSync,
   syncUrl: syncUrl,
   glidePill: glidePill,
   onHome: extHome
   });
  }

 let playerModulesP = null;
 function loadScriptOnce(src) {
   return new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = src;
    s.async = false;
    s.onload = () => resolve();
    s.onerror = () => reject(new Error('Failed to load ' + src));
    document.head.appendChild(s);
   });
  }

 function initPlayerModules() {
   if (transport && subtitles && menus) return;
   subtitles = window.LiteJelly.createSubtitles({
   state: state,
   el: el,
   session: playerSession,
   api: API,
   $$: $$,
   displayTime: displayTime,
   frameTime: frameTime,
   postJSON: postJSON,
   restartStream: restartStream,
   closeSubtitleMenu: closeSubtitleMenu,
   showToast: showToast
   });
   transport = window.LiteJelly.createTransport({
   video: el.video,
   state: state,
   session: playerSession,
   osdBadge: el.osdBadge,
   displayTime: displayTime,
   displayDuration: displayDuration,
   resolveLanding: resolveLanding,
   beginPlayback: beginPlayback,
   attachSubtitleTracks: attachSubtitleTracks,
   describePipeline: describePipeline,
   onRealign: () => { if (subtitles && subtitles.realign) subtitles.realign(); },
   onHlsLevels: onHlsLevels,
   onCodecFallback: (resumeAt) => {
    showToast('Switching to compatible video mode\u2026', 3000);
    restartStream({ compat: 1 }, resumeAt).catch(() => {});
   },
   onServerFallback: (plan, resumeAt, reason) => {
    if (!plan || !isExt(plan) || !Array.isArray(plan.servers) || plan.servers.length < 2) return false;
    if (state.extTriedVideoId !== plan.id) {
     state.extTriedVideoId = plan.id;
     state.extTriedServers = [];
    }
    const tried = state.extTriedServers;
    if (plan.server && tried.indexOf(plan.server) === -1) tried.push(plan.server);
    const next = plan.servers.find(s => s && s.id && tried.indexOf(s.id) === -1);
    if (!next) return false;
    tried.push(next.id);
    showToast('Server unavailable \u2014 trying ' + (next.label || next.id) + '\u2026', 3000);
    restartStream({ server: next.id, audio_type: state.audioType, quality: '' }, resumeAt).catch(() => {});
    return true;
   },
   reportDiag: payload => {
    postJSON(API.playbackDiag, payload).catch(() => {});
   },
   showBuffering: on => el.buffering.classList.toggle('hidden', !on),
   showToast: showToast
   });
   menus = window.LiteJelly.createMenuController({
   hostEl: el.player,
   showOSD: showOSD,
   onCloseAll: () => { hideTooltip(); closeSubtitleSearch(); }
   });
   menus.register('subtitle', {
   menu: el.subtitleMenu, button: el.btnSubtitles,
   render: renderSubtitleMenu, stickyOSD: true
   });
   menus.register('audio', {
   menu: el.audioMenu, button: el.btnAudio,
   canOpen: () => state.audioTracks.length >= 2,
   render: renderAudioMenu, stickyOSD: true
   });
   menus.register('server', {
   menu: el.serverMenu, button: el.btnServer,
   canOpen: () => isExt(state.playback), render: renderServerMenu, stickyOSD: true
   });
   menus.register('quality', {
   menu: el.qualityMenu, button: el.btnQuality,
   render: renderQualityMenu, stickyOSD: true
   });
   menus.register('options', {
   menu: el.optionsMenu, button: el.btnOptions,
   firstFocusSelector: '.opt-pill, .popup-item',
   render: () => {
    suppressFocusTooltip = true;
    hideTooltip();
    requestAnimationFrame(() => syncOptionsMenu(true));
   },
   stickyOSD: false
   });
   menus.register('timing', {
   menu: el.timingMenu, button: el.btnTiming,
   anchorTo: el.btnOptions, returnFocusTo: el.btnOptions,
   firstFocusSelector: '.timing-btn', render: renderTimingMenu, stickyOSD: true
   });
   try { if (localStorage.getItem('litejelly_stats') === '1') loadStats(); } catch (err) { /* private mode */ }
  }

 function ensurePlayerModules() {
   if (transport && subtitles && menus) return Promise.resolve();
   if (playerModulesP) return playerModulesP;
   playerModulesP = Promise.all([
    window.LiteJelly && window.LiteJelly.createTransport ? Promise.resolve() : loadScriptOnce('/static/transport.js'),
    window.LiteJelly && window.LiteJelly.createMenuController ? Promise.resolve() : loadScriptOnce('/static/player-menus.js'),
    window.LiteJelly && window.LiteJelly.createSubtitles ? Promise.resolve() : loadScriptOnce('/static/subtitles.js')
   ]).then(() => {
    initPlayerModules();
   }).catch(err => {
    playerModulesP = null;
    throw err;
   });
   return playerModulesP;
  }

 function init() {
   pendingRoute = parseRoute();
   const initialQuery = parseQueryParams(window.location.search);
   state.pendingPairCode = initialQuery.pair || '';
   const uiOverride = PROFILES.indexOf(initialQuery.ui) !== -1 ? initialQuery.ui : '';
   applyProfile(uiOverride || storedProfile() || detectProfile(), false);
   applyTheme(loadStoredTheme(), false);
   if (!uiOverride) watchInputModality();
   cacheElements();
   initModules();
   setupThumbObserver();
   bindLibraryEvents();
   bindPlayerEvents();
   window.addEventListener('scroll', syncTopbar, { passive: true });

   window.addEventListener('error', event => {
   showToast('Script error: ' + (event.message || 'unknown'), 8000);
   });

   let storedVolume = 1;
   try {
   const saved = parseFloat(localStorage.getItem('litejelly_volume'));
   if (!isNaN(saved)) storedVolume = saved;
   const savedQuality = localStorage.getItem('litejelly_quality');
   if (savedQuality) state.quality = savedQuality;
   const savedLevel = localStorage.getItem('litejelly_audio_level');
   if (savedLevel) state.audioLevel = savedLevel;
   // Retire legacy global sync offsets so one file's drift cannot poison others.
   localStorage.removeItem('litejelly_audio_offset');
   localStorage.removeItem('litejelly_subtitle_offset');
   } catch (err) { /* storage unavailable */ }
   applyVolume(storedVolume);
   updateQualityLabel();
   updateSyncLabel();
   updateTransportLabel();
   updateLevelLabel();
   if (playerStats) playerStats.syncButtonLabel();

   document.addEventListener('keydown', handleKeyDown);
   document.addEventListener('fullscreenchange', () => { syncFullscreenIcons(); placeSubtitleLayer(); });
   document.addEventListener('webkitfullscreenchange', () => { syncFullscreenIcons(); placeSubtitleLayer(); });
   document.addEventListener('fullscreenchange', syncToastMount);
   document.addEventListener('webkitfullscreenchange', syncToastMount);
   document.addEventListener('fullscreenchange', syncPhoneOrientationOnFullscreen);
   document.addEventListener('webkitfullscreenchange', syncPhoneOrientationOnFullscreen);
   // Not passive: the wheel has to be taken over while the rail can move.
   document.addEventListener('wheel', onRailWheel, { passive: false });

   window.addEventListener('popstate', event => {
   const next = event.state;
   if (state.view === 'PLAYER' && (!next || next.view !== 'PLAYER')) {
    exitPlayer(true);
   }
   if (next && next.view === 'PLAYER' && next.videoId) {
    if (state.view !== 'PLAYER' || playerSession.videoId !== next.videoId) {
     openVideo(next.videoId, { skipHistory: true });
    }
    return;
   }
   if (next && next.view === 'SERIES' && next.seriesId) {
    const route = parseRoute();
    if (state.seriesId !== next.seriesId || state.season !== route.season) {
     openSeries(next.seriesId, true, route.season);
    }
   } else if (next && next.view === 'FILM' && next.videoId) {
    if (state.detailId !== next.videoId) {
     openMovie(next.videoId, true);
    }
   } else if (state.seriesId || state.detailId) {
    closeSeries(true);
    const y = state.libraryScrollY || 0;
    requestAnimationFrame(() => window.scrollTo(0, y));
   }
   });

   window.addEventListener('resize', () => {
   if (state.view === 'LIBRARY') refreshPillGliders(true);
   });
   window.addEventListener('resize', debounce(() => {
   if (state.view === 'LIBRARY') {
    measureColumns();
    refreshPillGliders(true);
   }
   else placeSubtitleLayer();
   }, 200));
   if (document.fonts && document.fonts.ready) {
   document.fonts.ready.then(() => refreshPillGliders(true)).catch(() => {});
   }

   window.addEventListener('pagehide', () => saveProgress(true));
   document.addEventListener('visibilitychange', () => {
   if (document.hidden) saveProgress(true);
   else if (state.view === 'PLAYER' && !el.video.paused) acquireWakeLock();
   });

   loadConfig();
   startViewer();
  }

 let sseHiddenTimer = null;
 function disconnectEvents() {
   if (sseHiddenTimer) { clearTimeout(sseHiddenTimer); sseHiddenTimer = null; }
   if (state.eventSource) {
   try { state.eventSource.close(); } catch (err) { /* ignore */ }
   state.eventSource = null;
  }
  }

 function connectEvents() {
   if (!window.EventSource || state.eventSource) return;
   if (state.authRequired && !state.authUser) return;
   if (document.hidden) return;
   try {
   const source = new window.EventSource(API.events);
   state.eventSource = source;
   const refresh = debounce(async () => {
    if (state.view === 'LIBRARY') {
     await loadLibrary({ silent: true });
     announce('Library updated: ' + state.videos.length + ' items');
    }
   }, 600);
   source.addEventListener('scan', refresh);
   source.addEventListener('enrichment', refresh);
   } catch (err) { /* SSE optional */ }
  }

 window.addEventListener('pagehide', disconnectEvents);
 window.addEventListener('pageshow', () => { if (!document.hidden) connectEvents(); });
 document.addEventListener('visibilitychange', () => {
   if (document.hidden) {
   if (!sseHiddenTimer) sseHiddenTimer = setTimeout(disconnectEvents, 30000);
  } else {
   if (sseHiddenTimer) { clearTimeout(sseHiddenTimer); sseHiddenTimer = null; }
   connectEvents();
  }
  });

 if (document.readyState === 'loading') {
   document.addEventListener('DOMContentLoaded', init);
 } else {
   init();
  }
})();
