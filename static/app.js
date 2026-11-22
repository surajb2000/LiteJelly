/* LiteJelly web client.
 *
 * Card markup is cloned from a <template> and filled with textContent, so a
 * filename can never be interpreted as HTML.
 */
(function () {
  'use strict';

  // Android TV browsers are often several years behind desktop Chrome.
  (function polyfillLegacy() {
    if (!Element.prototype.replaceChildren) {
      const replaceChildren = function () {
        while (this.firstChild) this.removeChild(this.firstChild);
        for (let i = 0; i < arguments.length; i++) {
          const node = arguments[i];
          this.appendChild(typeof node === 'string' ? document.createTextNode(node) : node);
        }
      };
      [Element, Document, DocumentFragment].forEach(ctor => {
        if (ctor && ctor.prototype && !ctor.prototype.replaceChildren) {
          ctor.prototype.replaceChildren = replaceChildren;
        }
      });
    }

    if (!String.prototype.padStart) {
      String.prototype.padStart = function (length, pad) {
        let text = String(this);
        pad = pad === undefined ? ' ' : String(pad);
        while (text.length < length && pad.length) text = pad + text;
        return text.slice(-Math.max(length, String(this).length));
      };
    }

    if (!Element.prototype.remove) {
      Element.prototype.remove = function () {
        if (this.parentNode) this.parentNode.removeChild(this);
      };
    }
  })();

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
    library: '/api/library',
    rescan: '/api/rescan',
    playback: '/api/playback',
    seekpoint: '/api/seekpoint',
    skip: '/api/skip',
    progress: '/api/progress',
    thumbnail: '/api/thumbnail',
    trickplay: '/api/trickplay',
    artwork: '/api/artwork',
    image: '/api/image',
    series: '/api/series',
    details: '/api/details',
    subtitle: '/api/subtitle',
    subtitleList: '/api/subtitles',
    subtitleUpload: '/api/subtitles/upload',
    subtitleSearch: '/api/subtitles/search',
    subtitleFetch: '/api/subtitles/fetch',
    profiles: '/api/profiles'
  };

  const SEEK_SMALL = 10;
  // Matches the server's MIN_RESUME_SECONDS: below this nothing was watched.
  const MIN_RESUME = 15;
  const VOLUME_STEP = 0.1;
  const SPEEDS = [0.75, 1, 1.25, 1.5, 2];
  const PROGRESS_SAVE_INTERVAL = 10000;
  const SEEK_COMMIT_DELAY = 300;
  const OSD_TIMEOUT = 3500;

  const state = {
    view: 'LIBRARY',
    profile: 'desktop',
    viewer: null,
    viewers: [],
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
    columns: 4,
    ffmpegAvailable: false,
    playback: null,
    offset: 0,
    restartAt: null,        // where an in-flight restart is aiming
    restartToken: 0,
    scrubbing: false,
    seekTimer: null,
    pendingSeek: null,
    pendingForward: false,
    transport: 'direct',      // 'direct' | 'mse' | 'classic' for the current playback
    mseFailures: 0,
    osdTimer: null,
    stallTimer: null,
    lastSave: 0,
    lastSavedPosition: -1,
    speedIndex: 1,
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
    audioOffset: 0,
    appliedAudioOffset: 0,
    subtitleOffset: 0,
    timingStep: { subtitle: 10, audio: 50 },
    audioApplyTimer: null,
    subtitleTimer: null,
    subtitleSignature: null,
    lastCueKey: null,
    lastPointerMove: 0,
    continueWatching: [],
    upNextTimer: null,
    upNextRemaining: 0,
    skipSegment: null,
    skipRetry: null
  };

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  const el = {};
  const playerSession = new window.LiteJellyPlayerSession();
  playerSession.bind(state, ['playback', 'offset', 'restartAt', 'restartToken', 'transport',
    'pendingSeek', 'pendingForward', 'scrubbing', 'seekTimer', 'osdTimer', 'stallTimer', 'subtitleTimer',
    'audioApplyTimer', 'trickplayTimer', 'upNextTimer', 'skipRetry', 'activeSubtitle',
    'quality', 'audioTrack', 'audioLevel', 'audioOffset', 'subtitleOffset', 'burnSubtitle']);
  let cardTemplate = null;
  let thumbObserver = null;
  let thumbFallbackTimer = null;

  // --- Utilities -------------------------------------------------------
  function formatTime(seconds) {
    if (!isFinite(seconds) || seconds < 0) return '0:00';
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = Math.floor(seconds % 60);
    const mm = h > 0 ? String(m).padStart(2, '0') : String(m);
    return (h > 0 ? h + ':' : '') + mm + ':' + String(s).padStart(2, '0');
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
    const response = await fetch(url, { headers: { Accept: 'application/json' }, signal: signal });
    if (!response.ok) {
      let message = 'Request failed (' + response.status + ')';
      try {
        const body = await response.json();
        if (body && body.error) message = body.error;
      } catch (err) { /* fall back to the generic message */ }
      throw new Error(message);
    }
    return response.json();
  }

  function postJSON(url, payload, signal) {
    return fetch(url, {
      method: 'POST',
      signal: signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
  }

  function showToast(message, duration) {
    const toast = el.toast;
    if (!toast) return;
    toast.textContent = message;
    toast.classList.remove('hidden');
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => toast.classList.add('hidden'), duration || 2200);
  }

  // --- Fullscreen ------------------------------------------------------
  function fullscreenElement() {
    return document.fullscreenElement || document.webkitFullscreenElement ||
      document.mozFullScreenElement || document.msFullscreenElement || null;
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
      if (result && result.catch) result.catch(() => showToast('Fullscreen blocked'));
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
    $('.fs-icon-enter').classList.toggle('hidden', isFull);
    $('.fs-icon-exit').classList.toggle('hidden', !isFull);
  }

  // --- Screen wake lock ------------------------------------------------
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

  // --- Viewer profiles -------------------------------------------------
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

  async function startViewer() {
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
      loadLibrary();
    }
  }

  function chooseViewer(viewer, remember) {
    state.viewer = viewer;
    if (remember) {
      try {
        window.localStorage.setItem(VIEWER_KEY, String(viewer.id));
      } catch (err) { /* private mode: picked again next time */ }
    }
    renderViewerButton();
    closeViewerPicker();
    closeSeries();
    loadLibrary();
  }

  function renderViewerButton() {
    const show = state.viewers.length > 1 && !!state.viewer;
    el.viewerBtn.classList.toggle('hidden', !show);
    el.viewerBtn.textContent = show ? state.viewer.name : '';
    el.viewerBtn.title = show ? state.viewer.name + ' \u2014 switch profile' : 'Switch profile';
  }

  function viewerPickerOpen() {
    return !el.viewerPicker.classList.contains('hidden');
  }

  function openViewerPicker() {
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
    if (!el.viewerBtn.classList.contains('hidden')) el.viewerBtn.focus();
  }

  function handleViewerPickerKeys(event) {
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

  // --- Library ---------------------------------------------------------
  async function loadConfig() {
    try {
      const data = await getJSON(API.config);
      if (data.server_name) {
        el.serverName.textContent = data.server_name;
        document.title = data.server_name;
      }
      state.ffmpegAvailable = !!data.ffmpeg_available;
    } catch (err) { /* the library request reports connection problems */ }
  }

  async function loadLibrary(options) {
    const silent = options && options.silent;
    if (!silent) el.loading.classList.remove('hidden');
    try {
      const data = await getJSON(withViewer(API.library));
      state.videos = indexForSearch(Array.isArray(data.videos) ? data.videos : []);
      state.progress = data.progress || {};
      state.continueWatching = Array.isArray(data.continue_watching)
        ? data.continue_watching : [];
      state.ffmpegAvailable = !!data.ffmpeg_available;
      renderCategoryChips();
      renderGenreFilter();
      applyFilters();
    } catch (err) {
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
    }
  }

  function compareByName(a, b) {
    // Episodes share a series title, so fall back to season/episode numbers.
    const byTitle = (a.title || a.name || '').localeCompare(b.title || b.name || '', undefined,
      { numeric: true, sensitivity: 'base' });
    if (byTitle !== 0) return byTitle;
    return compareByEpisode(a, b);
  }

  function compareByEpisode(a, b) {
    if ((a.season || 0) !== (b.season || 0)) return (a.season || 0) - (b.season || 0);
    if ((a.episode || 0) !== (b.episode || 0)) return (a.episode || 0) - (b.episode || 0);
    return (a.filename || '').localeCompare(b.filename || '', undefined, { numeric: true });
  }

  function sortVideos(list) {
    const sorted = list.slice();
    switch (state.sort) {
      case 'name':
        sorted.sort(compareByName);
        break;
      case 'size':
        sorted.sort((a, b) => b.size - a.size);
        break;
      case 'folder':
        sorted.sort((a, b) =>
          (a.folder || '').localeCompare(b.folder || '', undefined, { numeric: true }) ||
          compareByName(a, b));
        break;
      default:
        sorted.sort((a, b) => b.modified_ts - a.modified_ts);
    }
    return sorted;
  }

  // --- Grouping --------------------------------------------------------

  function episodeCode(video) {
    if (video.season == null || video.episode == null) return '';
    return 'S' + String(video.season).padStart(2, '0') +
           'E' + String(video.episode).padStart(2, '0');
  }

  // Series are derived on the client so the payload stays a flat list.
  function groupIntoSeries(videos) {
    const series = new Map();
    videos.forEach(video => {
      if (!video.series_id) return;
      let group = series.get(video.series_id);
      if (!group) {
        group = {
          isSeries: true,
          id: video.series_id,
          title: video.title || video.name,
          category: video.category,
          episodes: [],
          seasons: {},
          newestTs: 0,
          size: 0
        };
        series.set(video.series_id, group);
      }
      group.episodes.push(video);
      if (video.season != null) group.seasons[video.season] = true;
      if (video.modified_ts > group.newestTs) {
        group.newestTs = video.modified_ts;
        group.newest = video;
      }
      group.size += video.size || 0;
    });
    return series;
  }

  function seriesById(id) {
    return groupIntoSeries(state.videos).get(id) || null;
  }

  // A series is sorted as if it were a single item with the newest episode's date.
  function buildEntries(videos) {
    const series = groupIntoSeries(videos);
    const seen = new Set();
    const entries = [];
    videos.forEach(video => {
      if (!video.series_id) {
        entries.push(video);
        return;
      }
      if (seen.has(video.series_id)) return;
      seen.add(video.series_id);
      const group = series.get(video.series_id);
      group.modified_ts = group.newestTs;
      group.name = group.title;
      entries.push(group);
    });
    return entries;
  }

  function categoryCounts() {
    const counts = { shows: 0, anime: 0, movies: 0 };
    state.videos.forEach(video => {
      if (counts[video.category] != null) counts[video.category] += 1;
    });
    return counts;
  }

  function renderCategoryChips() {
    const counts = categoryCounts();
    // A section with nothing in it is a dead end, so it is not offered.
    $$('.nav-link', el.mainNav).forEach(link => {
      const key = link.dataset.category;
      link.classList.toggle('hidden', key !== 'all' && !counts[key]);
    });
    if (!counts[state.category] && state.category !== 'all') {
      state.category = 'all';
    }
    syncNav();
  }

  // --- Search ----------------------------------------------------------

  /* Searching used to be a raw substring test against the composed label, so
   * "pokemon" missed "Pokémon" and "dragon s2e3" missed anything, because the
   * words had to appear in that order with the punctuation the file happened
   * to use. Accents are folded, punctuation becomes a gap, and each word is
   * matched on its own.
   */
  const COMBINING_MARKS = /[\u0300-\u036f]/g;
  // Only punctuation is replaced: a class of "not a-z0-9" would erase
  // Japanese and Cyrillic titles entirely.
  const PUNCTUATION = /[\s\-_.,:;!?()[\]{}'"’‘“”/\\|~`@#$%^&*+=<>]+/g;
  const EPISODE_TOKEN = /^s?(\d{1,3})[xe](\d{1,3})$/;

  function normalizeText(value) {
    let text = String(value == null ? '' : value).toLowerCase();
    // normalize is Chrome 34+, but a missing one must not break search.
    if (typeof text.normalize === 'function') {
      text = text.normalize('NFD').replace(COMBINING_MARKS, '');
    }
    return text.replace(PUNCTUATION, ' ').trim();
  }

  function pad2(value) {
    const text = String(value);
    return text.length < 2 ? '0' + text : text;
  }

  // s2e3, S02E03 and 2x03 all mean the same episode.
  function canonicalToken(token) {
    const match = EPISODE_TOKEN.exec(token);
    return match ? 's' + pad2(match[1]) + 'e' + pad2(match[2]) : token;
  }

  function indexForSearch(videos) {
    videos.forEach(video => {
      const parts = [video.title, video.episode_title, video.name,
        video.filename, video.folder];
      if (video.season != null && video.episode != null) {
        parts.push('s' + pad2(video.season) + 'e' + pad2(video.episode));
        parts.push(video.season + 'x' + pad2(video.episode));
      }
      if (video.year) parts.push(video.year);
      video.searchText = normalizeText(parts.join(' '));
      // "S.H.I.E.L.D." becomes "s h i e l d", which the word "shield" cannot
      // match, so keep a run-together copy as well - the same trick
      // series_key() uses on the server to group that show.
      video.searchFlat = video.searchText.split(' ').join('');
    });
    return videos;
  }

  function buildQuery(query) {
    const text = normalizeText(query);
    // Single letters match nearly every title, so they only count run
    // together: "s.h.i.e.l.d" is a word, not six conditions.
    const tokens = text ? text.split(' ').map(canonicalToken)
      .filter(token => token.length > 1) : [];
    return { tokens: tokens, flat: text.split(' ').join('') };
  }

  function matchesSearch(video, query) {
    const haystack = video.searchText || '';
    const flat = video.searchFlat || '';
    if (query.tokens.length) {
      let every = true;
      for (let i = 0; i < query.tokens.length; i++) {
        const token = query.tokens[i];
        if (haystack.indexOf(token) === -1 && flat.indexOf(token) === -1) {
          every = false;
          break;
        }
      }
      if (every) return true;
    }
    // Nothing left to match on when every word was a single letter.
    return !query.tokens.length && !!query.flat && flat.indexOf(query.flat) !== -1;
  }

  // --- Browsing filters -------------------------------------------------

  /* The chips used to sort by container - MP4, MKV, Other - which answers a
   * question about the file rather than about the viewing. What is actually
   * wanted is "what have I not seen yet".
   */
  function watchStateOf(video) {
    const entry = state.progress[video.id];
    if (!entry) return 'unwatched';
    if (entry.finished) return 'watched';
    return entry.position > MIN_RESUME ? 'started' : 'unwatched';
  }

  function genreList() {
    const counts = {};
    state.videos.forEach(video => {
      (video.genres || []).forEach(name => {
        counts[name] = (counts[name] || 0) + 1;
      });
    });
    return Object.keys(counts)
      .sort((a, b) => counts[b] - counts[a] || a.localeCompare(b))
      .slice(0, 20);
  }

  function renderGenreFilter() {
    const genres = genreList();
    // Nothing to choose between when the library has no metadata.
    el.genreControl.classList.toggle('hidden', genres.length < 2);
    if (genres.indexOf(state.genre) === -1) state.genre = 'all';

    const select = el.genreSelect;
    select.replaceChildren();
    const all = document.createElement('option');
    all.value = 'all';
    all.textContent = 'All genres';
    select.appendChild(all);
    genres.forEach(name => {
      const option = document.createElement('option');
      option.value = name;
      option.textContent = name;
      select.appendChild(option);
    });
    select.value = state.genre;
  }

  function applyFilters() {
    let list = state.videos;

    if (state.seriesId) {
      list = list.filter(video => video.series_id === state.seriesId);
      if (state.season !== 'all') {
        list = list.filter(video => String(video.season) === state.season);
      }
      state.filtered = list.slice().sort(compareByEpisode);
      state.entries = state.filtered;
      // The series page draws its own episode rows; the card grid would be a
      // second, worse copy of the same list.
      el.grid.classList.add('hidden');
      el.rails.classList.add('hidden');
      el.libraryHeader.classList.add('hidden');
      el.continueSection.classList.add('hidden');
      el.hero.classList.add('hidden');
      syncTopbar();
      renderEpisodes();
      return;
    }

    if (state.category !== 'all') {
      list = list.filter(video => video.category === state.category);
    }

    if (state.watch !== 'all') {
      list = list.filter(video => watchStateOf(video) === state.watch);
    }

    if (state.genre !== 'all') {
      list = list.filter(video => (video.genres || []).indexOf(state.genre) !== -1);
    }

    if (state.query) {
      const query = buildQuery(state.query);
      if (query.tokens.length || query.flat) {
        list = list.filter(video => matchesSearch(video, query));
      }
    }

    state.filtered = sortVideos(list);
    // Searching is a hunt for one file, so show episodes rather than series.
    state.entries = state.query ? state.filtered : buildEntries(state.filtered);
    renderHome();
    renderGrid();
  }

  /* The home view is a hero plus one rail per category. A flat grid is the
   * right answer once you have filtered or searched, but as a front page it
   * is a file browser rather than a library.
   */
  function isHomeView() {
    return !state.seriesId && !state.query && state.category === 'all'
      && state.watch === 'all' && state.genre === 'all';
  }

  function renderHome() {
    const home = isHomeView() && state.videos.length > 0;
    el.rails.classList.toggle('hidden', !home);
    el.grid.classList.toggle('hidden', home);
    // On home the hero is the heading and there is nothing to filter yet,
    // so the whole browse toolbar stays out of the way.
    el.libraryHeader.classList.toggle('hidden', home);
    renderContinueWatching();
    if (!home) {
      el.hero.classList.add('hidden');
      el.rails.replaceChildren();
      syncTopbar();
      return;
    }

    const pool = suggestionPool();
    const featured = renderHero(pool);
    syncTopbar();

    const fragment = document.createDocumentFragment();
    // The hero used to rank eight candidates and throw seven away, which made
    // its one slot look like the whole idea. They go here instead.
    const rest = buildRail({
      label: pool.rewatch ? 'Watch again' : 'Start something new',
      entries: suggestionEntries(pool, featured)
    });
    if (rest) fragment.appendChild(rest);
    RAILS.forEach(rail => {
      const section = buildRail(rail);
      if (section) fragment.appendChild(section);
    });
    el.rails.replaceChildren(fragment);
    ensureThumbnailsRequested();
  }

  const RAILS = [
    { category: 'shows', label: 'Shows' },
    { category: 'anime', label: 'Anime' },
    { category: 'movies', label: 'Films' }
  ];

  const RAIL_LIMIT = 20;

  /* The hero suggests something, it does not repeat the Continue watching
   * rail sitting directly beneath it. Resuming already has a row of its own,
   * so the one large slot on the page is better spent on a title you have
   * not started - and it carries no progress bar for the same reason.
   *
   * There is no recommendation engine here and inventing one would be
   * dishonest, so the eyebrow does not claim one. The pool is simply what you
   * have not begun, ranked by how well it presents, with a rotation that
   * changes by the day rather than on every render. A hero that reshuffles
   * whenever the library rescans is unusable.
   */
  function suggestionPool() {
    // Judged per show, not per episode. Counting only the episode meant a
    // series you were three episodes into could still be offered as something
    // new, via an episode you had not reached yet.
    const groups = {};
    state.videos.forEach(video => {
      const key = video.series_id || video.id;
      const group = groups[key] || (groups[key] = { total: 0, started: 0, done: 0 });
      group.total += 1;
      const entry = state.progress[video.id];
      if (!entry) return;
      if (entry.finished) group.done += 1;
      if (entry.finished || entry.position > MIN_RESUME) group.started += 1;
    });

    // One candidate per show, so a long series cannot flood the list.
    const seen = {};
    const fresh = [];
    const again = [];
    sortVideos(state.videos).forEach(video => {
      const key = video.series_id || video.id;
      if (seen[key]) return;
      const group = groups[key];
      if (!group.started) {
        seen[key] = true;
        fresh.push(video);
      } else if (group.done === group.total) {
        // Seen to the end, so Continue watching does not carry it either.
        seen[key] = true;
        again.push(video);
      }
    });

    // Anything left is part-watched and already sitting in the rail below.
    const pool = fresh.length ? fresh : again;
    return {
      ranked: pool.slice().sort((a, b) => score(b) - score(a)),
      rewatch: !fresh.length
    };
  }

  function heroSubject(pool) {
    const shortlist = pool.ranked.slice(0, Math.min(8, pool.ranked.length));
    if (!shortlist.length) return null;
    const day = Math.floor(Date.now() / 86400000);
    return { video: shortlist[day % shortlist.length], rewatch: pool.rewatch };
  }


  function firstEpisodeOf(seriesId) {
    const episodes = state.videos
      .filter(video => video.series_id === seriesId)
      .sort(compareByEpisode);
    return episodes[0];
  }

  function score(video) {
    let value = 0;
    if (video.has_backdrop) value += 4;
    if (video.has_poster) value += 3;
    if (video.imdb_rating != null) value += video.imdb_rating / 4;
    else if (video.rating != null) value += video.rating / 5;
    if (video.episode_title) value += 1;
    return value;
  }

  function renderHero(pool) {
    const subject = heroSubject(pool);
    if (!subject) {
      el.hero.classList.add('hidden');
      return null;
    }

    const video = subject.video;
    el.hero.classList.remove('hidden');
    // Not "Suggested": the pick is ranked by artwork and rotated by the day,
    // and there is no signal about taste anywhere in it.
    el.heroEyebrow.textContent = subject.rewatch ? 'Watch it again'
      : (video.series_id ? 'Show you have not started' : 'Film you have not started');
    el.heroTitle.textContent = video.title || video.name;

    const bits = [];
    if (video.imdb_rating != null) bits.push('\u2605 ' + video.imdb_rating);
    else if (video.rating != null) bits.push('\u2605 ' + video.rating);
    if (video.year) bits.push(video.year);
    if (video.category === 'anime') bits.push('Anime');
    el.heroMeta.textContent = bits.join(' \u00b7 ');

    el.heroPlot.textContent = '';
    loadHeroPlot(video);

    // "Play first episode" has to mean the first one, not whichever copy of
    // the show happened to sort to the top.
    const target = video.series_id ? firstEpisodeOf(video.series_id) : video;
    el.heroPlay.textContent = video.series_id ? '\u25b6  Play first episode' : '\u25b6  Play';
    el.heroPlay.onclick = () => openVideo(target.id);

    // Only a series has anywhere else to go.
    el.heroBrowse.classList.toggle('hidden', !video.series_id);
    el.heroBrowse.onclick = () => openSeries(video.series_id);

    // The poster is portrait, so it gets its own card rather than being
    // stretched across the backdrop.
    if (video.has_poster) {
      el.heroPoster.classList.remove('hidden');
      setImage(el.heroPosterImg,
               API.artwork + '?id=' + encodeURIComponent(video.id));
    } else {
      el.heroPoster.classList.add('hidden');
    }

    // A real backdrop is landscape art. An episode's own frame is only a
    // fallback, and a portrait poster is never used here.
    const src = video.has_backdrop
      ? API.artwork + '?id=' + encodeURIComponent(video.id) + '&kind=backdrop'
      : API.thumbnail + '?id=' + encodeURIComponent(video.id);
    setImage(el.heroImage, src);
    return video;
  }

  async function loadHeroPlot(video) {
    try {
      const data = await getJSON(API.details + '?id=' + encodeURIComponent(video.id));
      const meta = (data && data.metadata) || {};
      const plot = meta.series_plot || meta.plot || '';
      // The library may have moved on while this was in flight.
      if (el.heroTitle.textContent === (video.title || video.name)) {
        el.heroPlot.textContent = plot;
      }
    } catch (err) {
      // No plot is not worth a message.
    }
  }

  /* The pool holds one episode per show, so a series card built from it alone
   * would claim the show had a single episode. The counts come from the whole
   * library instead.
   */
  function suggestionEntries(pool, featured) {
    const series = groupIntoSeries(state.videos);
    const skip = featured ? (featured.series_id || featured.id) : null;
    const entries = [];
    pool.ranked.forEach(video => {
      const key = video.series_id || video.id;
      if (key === skip) return;
      if (!video.series_id) {
        entries.push(video);
        return;
      }
      const group = series.get(video.series_id);
      if (!group) return;
      group.name = group.title;
      group.modified_ts = group.newestTs;
      entries.push(group);
    });
    return entries;
  }

  function buildRail(spec) {
    let entries = spec.entries;
    if (!entries) {
      const list = state.videos.filter(video => video.category === spec.category);
      entries = buildEntries(sortVideos(list));
    }
    entries = entries.slice(0, RAIL_LIMIT);
    if (!entries.length) return null;

    const section = document.createElement('section');
    section.className = 'rail-section';

    const head = document.createElement('div');
    head.className = 'rail-head';
    const heading = document.createElement('h2');
    heading.className = 'rail-title';
    heading.textContent = spec.label;
    head.appendChild(heading);

    // Only a category rail has a full page to send you to.
    if (spec.category) {
      const more = document.createElement('button');
      more.type = 'button';
      more.className = 'rail-more';
      more.textContent = 'See all';
      more.addEventListener('click', () => selectCategory(spec.category));
      head.appendChild(more);
    }
    section.appendChild(head);

    const row = document.createElement('div');
    row.className = 'rail';
    row.setAttribute('role', 'list');
    entries.forEach(entry => {
      const card = entry.isSeries ? buildSeriesCard(entry) : buildCard(entry, false);
      card.classList.add('rail-card');
      row.appendChild(card);
    });
    section.appendChild(row);
    return section;
  }

  function syncTopbar() {
    const hasHero = !el.hero.classList.contains('hidden');
    document.body.classList.toggle('no-hero', !hasHero);
    document.body.classList.toggle('at-top', hasHero && window.pageYOffset < 40);
  }

  function selectCategory(key) {
    state.category = key;
    state.query = '';
    el.searchInput.value = '';
    syncNav();
    applyFilters();
    window.scrollTo(0, 0);
    focusFirstCard();
  }

  function syncNav() {
    $$('.nav-link', el.mainNav).forEach(link => {
      const on = link.dataset.category === state.category;
      link.classList.toggle('active', on);
      if (on) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });
    const label = { all: 'Media Library', shows: 'Shows', anime: 'Anime',
                    movies: 'Films' }[state.category] || 'Media Library';
    if (!state.seriesId) el.sectionTitle.textContent = label;
  }

  function openSeries(seriesId) {
    const group = seriesById(seriesId);
    if (!group) return;
    state.seriesId = seriesId;
    state.season = 'all';
    state.seriesData = null;
    renderSeriesHeader(group);
    applyFilters();
    loadSeries(seriesId);
    window.scrollTo(0, 0);
  }

  function closeSeries() {
    if (!state.seriesId) return false;
    state.seriesId = null;
    state.season = 'all';
    state.seriesData = null;
    renderSeriesHeader(null);
    applyFilters();
    return true;
  }

  /* One request for the whole page: the plot of every episode, the cast and
   * which artwork exists. Asking per row would be one request per episode.
   */
  async function loadSeries(seriesId) {
    try {
      const data = await getJSON(withViewer(API.series + '?id=' + encodeURIComponent(seriesId)));
      if (state.seriesId !== seriesId) return;
      state.seriesData = data;
      renderSeriesHero(data);
      renderEpisodes();
      renderCast(data.cast || []);
    } catch (err) {
      // The episode rows still work from the library listing alone.
      renderEpisodes();
    }
  }

  function renderSeriesHero(data) {
    el.seriesHero.classList.remove('hidden');
    el.seriesTitle.textContent = data.title || '';

    const bits = [];
    const rating = data.imdb_rating != null ? data.imdb_rating : data.rating;
    if (rating != null) bits.push('\u2605 ' + rating);
    if (data.year) bits.push(data.year);
    const seasons = {};
    (data.episodes || []).forEach(ep => { seasons[ep.season] = true; });
    const seasonCount = Object.keys(seasons).length;
    if (seasonCount > 1) bits.push(seasonCount + ' seasons');
    const count = (data.episodes || []).length;
    bits.push(count + (count === 1 ? ' episode' : ' episodes'));
    if (data.genres && data.genres.length) bits.push(data.genres.slice(0, 3).join(', '));
    el.seriesMeta.textContent = bits.join(' \u00b7 ');
    el.seriesSummary.textContent = data.plot || '';

    const next = nextUnwatched(data.episodes || []);
    el.seriesPlay.textContent = next.resume
      ? '\u25b6  Resume ' + next.code : '\u25b6  Play ' + next.code;
    el.seriesPlay.onclick = () => openVideo(next.id);

    if (data.poster_id) {
      setImage(el.seriesPosterImg,
               API.artwork + '?id=' + encodeURIComponent(data.poster_id));
      el.seriesPoster.classList.remove('hidden');
    } else {
      el.seriesPoster.classList.add('hidden');
    }

    const backdrop = data.backdrop_id
      ? API.artwork + '?id=' + encodeURIComponent(data.backdrop_id) + '&kind=backdrop'
      : (count ? API.thumbnail + '?id=' + encodeURIComponent(data.episodes[0].id) : '');
    if (backdrop) setImage(el.seriesBackdrop, backdrop);
  }

  function nextUnwatched(episodes) {
    for (let i = 0; i < episodes.length; i++) {
      const ep = episodes[i];
      if (!ep.finished) {
        return { id: ep.id, code: episodeLabel(ep),
                 resume: ep.position > 15 };
      }
    }
    const first = episodes[0] || {};
    return { id: first.id, code: episodeLabel(first), resume: false };
  }

  function episodeLabel(ep) {
    if (ep.season == null || ep.episode == null) return '';
    return 'S' + String(ep.season).padStart(2, '0')
      + 'E' + String(ep.episode).padStart(2, '0');
  }

  function setImage(img, src) {
    if (img.dataset.src === src && img.getAttribute('src')) return;
    img.dataset.src = src;
    img.dataset.attempt = '0';
    img.classList.remove('loaded');
    img.removeAttribute('src');
    attemptThumbnail(img, src);
  }

  function renderEpisodes() {
    const data = state.seriesData;
    el.episodeSection.classList.toggle('hidden', !state.seriesId);
    if (!state.seriesId) {
      el.episodeList.replaceChildren();
      return;
    }

    // Fall back to the library listing when the detail call has not landed.
    const rows = data && data.episodes
      ? data.episodes
      : state.filtered.map(video => ({
          id: video.id, season: video.season, episode: video.episode,
          title: video.episode_title || '', plot: '', aired: '',
          runtime: null, position: 0, duration: 0, finished: false
        }));

    const visible = state.season === 'all'
      ? rows : rows.filter(row => String(row.season) === state.season);

    const fragment = document.createDocumentFragment();
    visible.forEach(row => fragment.appendChild(buildEpisodeRow(row)));
    el.episodeList.replaceChildren(fragment);
  }

  function buildEpisodeRow(row) {
    // A wrapper rather than one big button: the row carries a second control,
    // and a button may not contain another button.
    const node = document.createElement('div');
    node.className = 'episode-row';
    node.dataset.id = row.id;
    node.setAttribute('role', 'listitem');

    const main = document.createElement('button');
    main.type = 'button';
    main.className = 'episode-main';
    const code = episodeLabel(row);
    const heading = (row.episode != null ? row.episode + '. ' : '')
      + (row.title || 'Episode ' + (row.episode != null ? row.episode : ''));
    main.setAttribute('aria-label', 'Play ' + (code ? code + ' ' : '') + heading);

    const still = document.createElement('span');
    still.className = 'episode-still';
    const pad = document.createElement('span');
    pad.className = 'episode-still-pad';
    still.appendChild(pad);
    const img = document.createElement('img');
    img.alt = '';
    img.decoding = 'async';
    img.dataset.src = API.thumbnail + '?id=' + encodeURIComponent(row.id);
    still.appendChild(img);

    if (row.duration && row.position > 0 && !row.finished) {
      const bar = document.createElement('span');
      bar.className = 'episode-progress';
      const fill = document.createElement('span');
      fill.style.width =
        (Math.min(1, row.position / row.duration) * 100).toFixed(1) + '%';
      bar.appendChild(fill);
      still.appendChild(bar);
    }
    main.appendChild(still);

    const body = document.createElement('span');
    body.className = 'episode-body';
    const title = document.createElement('span');
    title.className = 'episode-heading';
    title.textContent = heading;
    body.appendChild(title);

    if (row.plot) {
      const plot = document.createElement('span');
      plot.className = 'episode-synopsis';
      plot.textContent = row.plot;
      body.appendChild(plot);
    }

    const sub = document.createElement('span');
    sub.className = 'episode-sub';
    const subBits = [];
    if (code) subBits.push(code);
    if (row.runtime) subBits.push(row.runtime + ' min');
    if (row.aired) subBits.push('Aired ' + formatDate(row.aired));
    sub.textContent = subBits.join(' \u00b7 ');
    body.appendChild(sub);
    main.appendChild(body);

    const go = document.createElement('span');
    go.className = 'episode-go';
    go.setAttribute('aria-hidden', 'true');
    go.textContent = '\u25b6';
    main.appendChild(go);

    main.addEventListener('click', () => openVideo(row.id));
    node.appendChild(main);
    node.appendChild(watchedToggle(row));

    if (thumbObserver) thumbObserver.observe(node);
    else loadThumbnail(img);
    return node;
  }

  /* Marking something watched without sitting through it.
   *
   * The progress store has recorded a finished flag all along and the API has
   * always accepted one; there was simply no control that set it.
   */
  function watchedToggle(row) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'episode-watch';
    paintWatched(button, row.finished);
    button.addEventListener('click', () => toggleWatched(row, button));
    return button;
  }

  function paintWatched(button, finished) {
    button.classList.toggle('is-watched', !!finished);
    button.textContent = finished ? '\u2713' : '\u25cb';
    button.title = finished ? 'Mark as unwatched' : 'Mark as watched';
    button.setAttribute('aria-label', button.title);
    button.setAttribute('aria-pressed', finished ? 'true' : 'false');
  }

  async function toggleWatched(row, button) {
    const finished = !row.finished;
    // Without a real duration the store cannot tell "finished" from "at the
    // start", so fall back to the runtime the metadata gave us.
    const duration = row.duration || (row.runtime ? row.runtime * 60 : 0);
    try {
      await postJSON(API.progress, viewerPayload({
        id: row.id,
        position: finished ? duration : 0,
        duration: duration,
        finished: finished
      }));
    } catch (err) {
      showToast('Could not update: ' + err.message, 4000);
      return;
    }

    row.finished = finished;
    row.position = finished ? duration : 0;
    paintWatched(button, finished);
    state.progress[row.id] = { position: row.position, duration: duration,
                               finished: finished };
    const bar = $('.episode-progress', button.parentElement);
    if (bar) bar.remove();
    showToast(finished ? 'Marked as watched' : 'Marked as unwatched', 2000);
  }

  function renderCast(cast) {
    const usable = cast.filter(member => member.image);
    el.castSection.classList.toggle('hidden', !usable.length);
    if (!usable.length) {
      el.castRow.replaceChildren();
      return;
    }
    const fragment = document.createDocumentFragment();
    usable.forEach(member => {
      const item = document.createElement('div');
      item.className = 'cast-member';
      item.setAttribute('role', 'listitem');

      const portrait = document.createElement('div');
      portrait.className = 'cast-portrait';
      const img = document.createElement('img');
      img.alt = '';
      img.decoding = 'async';
      img.loading = 'lazy';
      img.src = API.image + '?h=' + encodeURIComponent(member.image);
      portrait.appendChild(img);
      item.appendChild(portrait);

      const name = document.createElement('span');
      name.className = 'cast-name';
      name.textContent = member.name;
      item.appendChild(name);

      if (member.character) {
        const role = document.createElement('span');
        role.className = 'cast-role';
        role.textContent = member.character;
        item.appendChild(role);
      }
      fragment.appendChild(item);
    });
    el.castRow.replaceChildren(fragment);
  }

  function renderSeriesHeader(group) {
    el.seasonChips.classList.add('hidden');

    if (!group) {
      el.seriesHero.classList.add('hidden');
      el.episodeSection.classList.add('hidden');
      el.castSection.classList.add('hidden');
      el.episodeList.replaceChildren();
      el.castRow.replaceChildren();
      renderCategoryChips();
      return;
    }

    const seasons = Object.keys(group.seasons).map(Number).sort((a, b) => a - b);
    if (seasons.length > 1) {
      const fragment = document.createDocumentFragment();
      fragment.appendChild(seasonChip('all', 'All seasons'));
      seasons.forEach(season => {
        fragment.appendChild(seasonChip(String(season), 'Season ' + season));
      });
      el.seasonChips.replaceChildren(fragment);
      el.seasonChips.classList.remove('hidden');
    }
  }

  function seasonChip(value, label) {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'chip' + (state.season === value ? ' active' : '');
    chip.dataset.season = value;
    chip.setAttribute('aria-pressed', state.season === value ? 'true' : 'false');
    chip.textContent = label;
    chip.addEventListener('click', () => {
      state.season = value;
      $$('.chip', el.seasonChips).forEach(other => {
        const on = other.dataset.season === value;
        other.classList.toggle('active', on);
        other.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      renderEpisodes();
    });
    return chip;
  }

  function focusFirstCard() {
    requestAnimationFrame(() => {
      const first = $('.card', el.grid) || $('.card', el.library);
      if (first) first.focus();
    });
  }

  function progressFraction(video) {
    const entry = state.progress[video.id];
    if (!entry || entry.finished || !entry.duration) return 0;
    return Math.min(1, Math.max(0, entry.position / entry.duration));
  }

  function buildCard(video, episodeStyle) {
    const card = cardTemplate.content.firstElementChild.cloneNode(true);
    card.dataset.id = video.id;
    card.setAttribute('aria-label', 'Play ' + video.name);
    card.title = video.filename;

    // Inside a series the heading can drop the show name; anywhere else it
    // would leave "Episode 2" with no idea which show that is.
    const inSeries = episodeStyle === undefined ? !!state.seriesId : episodeStyle;
    const heading = inSeries ? episodeHeading(video) : video.name;
    $('.card-title', card).textContent = heading;
    $('.card-letter', card).textContent = (heading || '?').charAt(0).toUpperCase();
    $('.card-size', card).textContent = video.size_human || '';
    $('.card-date', card).textContent = formatDate(video.modified);

    const code = episodeCode(video);
    if (inSeries && code) {
      const sub = $('.card-subtitle', card);
      sub.textContent = code;
      sub.classList.remove('hidden');
    }

    const badge = $('.card-badge', card);
    badge.textContent = (video.extension || '').toUpperCase();
    badge.classList.add('ext-' + (video.extension || 'unknown').toLowerCase());

    const fraction = progressFraction(video);
    if (fraction > 0.01) {
      const wrap = $('.card-progress', card);
      wrap.classList.remove('hidden');
      $('.card-progress-fill', wrap).style.width = (fraction * 100).toFixed(1) + '%';
    }

    const img = $('.thumb-img', card);
    const shape = artworkShape(video, inSeries);
    card.classList.add('shape-' + shape);
    img.dataset.src = artworkUrl(video, shape);
    if (thumbObserver) thumbObserver.observe(card);
    else loadThumbnail(img);

    return card;
  }

  /* Posters are portrait and episode stills are landscape, so the shape has
   * to follow the content. Forcing both into one box is what cropped every
   * poster to a slice, and what made a series look like the same picture
   * repeated once per episode.
   */
  function artworkUrl(video, shape) {
    // An episode's own frame identifies it; the series poster does not.
    if (shape === 'still' || !video.has_poster) {
      return API.thumbnail + '?id=' + encodeURIComponent(video.id);
    }
    return API.artwork + '?id=' + encodeURIComponent(video.id);
  }

  function artworkShape(video, inSeries) {
    if (inSeries || (video.episode != null && video.series_id)) return 'still';
    return video.has_poster ? 'poster' : 'still';
  }

  // Without an episode name, repeating the show title on every row says
  // nothing; the number at least identifies the episode.
  function episodeHeading(video) {
    if (video.episode_title) return video.episode_title;
    if (video.episode != null) return 'Episode ' + video.episode;
    return video.title || video.name;
  }

  function buildSeriesCard(group) {
    const card = cardTemplate.content.firstElementChild.cloneNode(true);
    card.dataset.seriesId = group.id;
    card.classList.add('series-card');
    card.setAttribute('aria-label', 'Open ' + group.title);
    card.title = group.title;

    $('.card-title', card).textContent = group.title;
    $('.card-letter', card).textContent = (group.title || '?').charAt(0).toUpperCase();

    const count = group.episodes.length;
    const sub = $('.card-subtitle', card);
    sub.textContent = count + (count === 1 ? ' episode' : ' episodes');
    sub.classList.remove('hidden');

    $('.card-size', card).textContent = humanSize(group.size);
    $('.card-date', card).textContent = group.newest ? formatDate(group.newest.modified) : '';

    const badge = $('.card-badge', card);
    badge.textContent = group.category === 'anime' ? 'ANIME' : 'SERIES';
    badge.classList.add('badge-series');

    // Resume marker for whichever episode is part-watched.
    const started = group.episodes.find(episode => progressFraction(episode) > 0.01);
    if (started) {
      const wrap = $('.card-progress', card);
      wrap.classList.remove('hidden');
      $('.card-progress-fill', wrap).style.width =
        (progressFraction(started) * 100).toFixed(1) + '%';
    }

    const poster = group.episodes.slice().sort(compareByEpisode)[0] || group.newest;
    const img = $('.thumb-img', card);
    if (poster) {
      // A series is represented by its poster, never by one episode's frame.
      const shape = poster.has_poster ? 'poster' : 'still';
      card.classList.add('shape-' + shape);
      img.dataset.src = artworkUrl(poster, shape);
      if (thumbObserver) thumbObserver.observe(card);
      else loadThumbnail(img);
    }

    return card;
  }

  function humanSize(bytes) {
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let value = bytes || 0;
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) {
      value /= 1024;
      unit += 1;
    }
    return value.toFixed(1) + ' ' + units[unit];
  }

  // The server answers 202 while a thumbnail is still being made, which the
  // browser reports as a load error. Retrying is what makes them appear on a
  // slow machine; giving up on the first failure left every card blank.
  const THUMB_RETRY_DELAYS = [1500, 4000, 9000, 20000];

  function loadThumbnail(img) {
    if (!img.dataset.src || img.getAttribute('src')) return;
    attemptThumbnail(img, img.dataset.src);
  }

  function attemptThumbnail(img, src) {
    img.addEventListener('load', () => {
      img.classList.add('loaded');
      const letter = $('.card-letter', img.parentElement);
      if (letter) letter.classList.add('hidden');
    }, { once: true });
    img.addEventListener('error', () => retryThumbnail(img), { once: true });
    img.src = src;
  }

  function retryThumbnail(img) {
    img.removeAttribute('src');
    const attempt = Number(img.dataset.attempt || 0);
    if (attempt >= THUMB_RETRY_DELAYS.length) return;  // Keep the letter.
    img.dataset.attempt = String(attempt + 1);
    setTimeout(() => {
      if (!document.body.contains(img)) return;
      // Cache-bust so the browser does not reuse the 202 as the answer.
      attemptThumbnail(img, img.dataset.src + '&try=' + img.dataset.attempt);
    }, THUMB_RETRY_DELAYS[attempt]);
  }

  function setupThumbObserver() {
    if (!('IntersectionObserver' in window)) return;
    // Observe the card, not the <img>. The image is absolutely positioned
    // inside a padding-ratio box, and an engine that resolves its percentage
    // height to zero gives it no layout box, which the observer never reports.
    thumbObserver = new IntersectionObserver((entries, observer) => {
      entries.forEach(entry => {
        if (!entry.isIntersecting) return;
        observer.unobserve(entry.target);
        const img = $('.thumb-img', entry.target)
          || $('img[data-src]', entry.target);
        if (img) loadThumbnail(img);
      });
    }, { rootMargin: '300px 0px' });
  }

  // Safety net for engines where the observer never reports anything. Without
  // it, a TV browser that misbehaves here shows no thumbnails at all, forever.
  function ensureThumbnailsRequested() {
    clearTimeout(thumbFallbackTimer);
    thumbFallbackTimer = setTimeout(() => {
      const images = $$('.thumb-img', el.library);
      if (!images.length) return;
      if (images.some(img => img.getAttribute('src'))) return;
      images.forEach(loadThumbnail);
    }, 2500);
  }

  function renderGrid() {
    const entries = state.entries;
    const count = entries.length;
    const videoCount = state.filtered.length;
    el.mediaCount.textContent = videoCount + (videoCount === 1 ? ' video' : ' videos');

    if (!count) {
      el.grid.replaceChildren();
      el.emptyTitle.textContent = state.videos.length ? 'No matches' : 'No videos found';
      el.emptyHint.textContent = state.videos.length
        ? 'Try a different search or filter.'
        : 'Add a media folder on the admin page, then rescan.';
      el.emptyState.classList.remove('hidden');
      return;
    }

    el.emptyState.classList.add('hidden');
    const fragment = document.createDocumentFragment();
    entries.forEach(entry => {
      fragment.appendChild(entry.isSeries ? buildSeriesCard(entry) : buildCard(entry));
    });
    el.grid.replaceChildren(fragment);
    // Portrait tiles want a narrower column than landscape ones, and a grid
    // cannot size its tracks from the shape of its children.
    el.grid.classList.toggle('grid-poster',
                             !state.seriesId && $$('.shape-poster', el.grid).length
                               > $$('.shape-still', el.grid).length);
    requestAnimationFrame(measureColumns);
    ensureThumbnailsRequested();
  }

  function renderContinueWatching() {
    // The server decides what belongs here: one row per series, and the next
    // episode once the last one was finished.
    const byId = new Map(state.videos.map(video => [video.id, video]));
    const items = state.continueWatching
      .map(entry => ({ video: byId.get(entry.id), entry: entry }))
      .filter(item => item.video);

    // Filtering or searching is a deliberate narrowing; a resume rail on top
    // of it is just noise. The hero already covers the first of these.
    if (!items.length || !isHomeView()) {
      el.continueSection.classList.add('hidden');
      el.continueRow.replaceChildren();
      return;
    }

    const fragment = document.createDocumentFragment();
    items.forEach(item => {
      const card = buildCard(item.video, false);
      card.classList.add('rail-card');
      // Always a landscape frame here: these are episodes in progress.
      card.classList.remove('shape-poster');
      card.classList.add('shape-still');
      const img = $('.thumb-img', card);
      img.dataset.src = artworkUrl(item.video, 'still');
      const meta = $('.card-meta', card);
      const label = document.createElement('span');
      if (item.entry.next_up) {
        label.textContent = 'Next episode';
      } else {
        const left = Math.max(0, item.entry.duration - item.entry.position);
        label.textContent = item.entry.duration
          ? formatTime(left) + ' left'
          : 'Resume';
      }
      meta.replaceChildren(label);
      fragment.appendChild(card);
    });
    el.continueRow.replaceChildren(fragment);
    el.continueSection.classList.remove('hidden');
  }

  /* Rails hide their scrollbar, so a wheel has to move them.
   *
   * Measured: with the bar visible it ate 10px of every rail, and a wheel
   * over a rail scrolled the page anyway - dragging the bar was the only way
   * a mouse could reach the rest of the row. The page still scrolls once the
   * rail has nothing left to give, so a row never traps the wheel.
   */
  function onRailWheel(event) {
    const rail = event.target.closest && event.target.closest('.rail');
    if (!rail) return;
    const limit = rail.scrollWidth - rail.clientWidth;
    if (limit <= 0) return;

    // Lines rather than pixels on some mice; 16px is roughly one line.
    const step = event.deltaMode === 1 ? event.deltaY * 16 : event.deltaY;
    if (!step || Math.abs(step) <= Math.abs(event.deltaX)) return;
    if ((step < 0 && rail.scrollLeft <= 0) || (step > 0 && rail.scrollLeft >= limit)) return;

    rail.scrollLeft = Math.max(0, Math.min(limit, rail.scrollLeft + step));
    event.preventDefault();
  }

  function measureColumns() {
    const cards = $$('.card', el.grid);
    if (cards.length < 2) {
      state.columns = 1;
      return;
    }
    const firstTop = cards[0].offsetTop;
    let columns = 1;
    for (let i = 1; i < cards.length; i++) {
      if (cards[i].offsetTop === firstTop) columns++;
      else break;
    }
    state.columns = columns;
  }

  // --- Playback --------------------------------------------------------
  function displayTime() {
    if (!state.playback) return 0;
    // Restarting tears the element down and rebuilds state.offset, so for a
    // moment both read 0 (measured at 130ms here, longer on a slow box).
    // Reporting 0 made a second press restart the film from the beginning.
    if (state.restartAt !== null) return state.restartAt;
    const current = el.video.currentTime || 0;
    return state.playback.native_seek ? current : state.offset + current;
  }

  /* Rebuilds the plan with one setting changed and resumes where we were.
   *
   * Every caller used to read the clock, await, then call startPlayback. Two
   * of those overlapping raced twice over: the clock reads 0 mid-restart, and
   * the slower response could land last and win. The token makes the newest
   * press the only one that can finish.
   */
  async function restartStream(extra) {
    const plan = state.playback;
    if (!plan) return null;

    const at = displayTime();
    playerSession.target = state.pendingSeek !== null ? state.pendingSeek : at;
    playerSession.cancel('source');
    state.restartAt = at;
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

  // Every request that rebuilds a plan has to carry the same choices, or
  // switching one of them silently resets the others.
  function playbackQuery(videoId, extra) {
    let query = withViewer(API.playback + '?id=' + encodeURIComponent(videoId)) +
      '&quality=' + encodeURIComponent((extra && extra.quality) || state.quality) +
      '&adelay=' + encodeURIComponent(extra && 'adelay' in extra ? extra.adelay : state.audioOffset);
    const audio = extra && 'audio' in extra ? extra.audio : state.audioTrack;
    if (audio >= 0) query += '&audio=' + encodeURIComponent(audio);
    const level = extra && 'level' in extra ? extra.level : state.audioLevel;
    if (level && level !== 'off') query += '&level=' + encodeURIComponent(level);
    const subtitle = extra && 'sub' in extra ? extra.sub : state.burnSubtitle;
    if (subtitle) query += '&sub=' + encodeURIComponent(subtitle);
    return query;
  }

  async function openVideo(videoId) {
    const video = state.videos.find(item => item.id === videoId);
    if (!video) return;

    if (state.playback) saveProgress(true);
    playerSession.begin(videoId);
    state.burnSubtitle = '';
    const operation = playerSession.next('plan');
    mseTeardown();
    clearSubtitleTracks();
    el.video.pause();
    el.video.removeAttribute('src');
    cancelUpNext();
    el.osdTitle.textContent = video.name;
    el.osdBadge.textContent = 'Loading...';
    showPlayerView();
    el.buffering.classList.remove('hidden');
    showOSD(true);

    try {
      const plan = await getJSON(playbackQuery(videoId, { audio: -1 }), operation.signal);
      if (!playerSession.current(operation)) return;
      operation.finished = true;
      startPlayback(plan);
    } catch (err) {
      if (!playerSession.current(operation)) return;
      el.buffering.classList.add('hidden');
      showToast('Cannot play this file: ' + err.message, 5000);
      exitPlayer();
    }
  }

  // --- Up next ---------------------------------------------------------

  // How long before the end the next episode is offered, when the credits
  // position is not known.
  const UP_NEXT_LEAD = 30;

  function playSibling(key) {
    const target = state.playback && state.playback[key];
    if (!target) return;
    // Record where we got to before moving on, or the jump loses the position.
    saveProgress(true);
    openVideo(target);
  }

  function syncEpisodeButtons(plan) {
    el.btnPrevEpisode.classList.toggle('hidden', !(plan && plan.prev_id));
    el.btnNextEpisode.classList.toggle('hidden', !(plan && plan.next_id));
  }

  // --- Skip intro / credits --------------------------------------------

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

  function syncSkipButton() {
    if (state.view !== 'PLAYER' || pendingUpNext()) {
      el.skipSegment.classList.add('hidden');
      return;
    }
    const segment = currentSkipSegment();
    if (!segment) {
      el.skipSegment.classList.add('hidden');
      state.skipSegment = null;
      return;
    }
    if (state.skipSegment !== segment) {
      state.skipSegment = segment;
      el.skipSegment.textContent = segment.label;
    }
    el.skipSegment.classList.remove('hidden');
  }

  function skipCurrentSegment() {
    const segment = state.skipSegment;
    if (!segment) return;
    el.skipSegment.classList.add('hidden');
    state.skipSegment = null;
    // Landing before the end would put us back inside the segment.
    seekTo(segment.end, true);
  }

  // A lookup that was still in flight when playback began; ask again rather
  // than let the episode play as though it had no intro.
  const SKIP_RETRY_DELAYS = [2500, 6000, 15000];

  function cancelSkipRetry() {
    if (state.skipRetry) clearTimeout(state.skipRetry);
    state.skipRetry = null;
  }

  function scheduleSkipRetry(plan, attempt) {
    cancelSkipRetry();
    if (!plan.skip_pending || attempt >= SKIP_RETRY_DELAYS.length) return;
    state.skipRetry = setTimeout(async () => {
      state.skipRetry = null;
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
    }, SKIP_RETRY_DELAYS[attempt]);
  }

  function renderSegmentMarkers(plan) {
    const bar = el.segmentMarkers;
    if (!bar) return;
    while (bar.firstChild) bar.removeChild(bar.firstChild);

    const duration = plan && plan.duration;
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
   * the app having stopped. Where the credits are known the card comes up
   * with them; otherwise it uses a fixed lead. The episode keeps playing
   * underneath either way.
   */
  function upNextLeadIn(duration) {
    const credits = ((state.playback && state.playback.skip_segments) || [])
      .find(segment => segment.kind === 'credits');
    if (credits && credits.start > 0 && credits.start < duration) {
      return duration - credits.start;
    }
    return UP_NEXT_LEAD;
  }

  function maybeShowUpNext() {
    const plan = state.playback;
    if (!plan || state.upNextDismissed || pendingUpNext()) return;
    if (!plan.next_id) return;

    const duration = displayDuration();
    if (!duration) return;
    const remaining = duration - displayTime();
    if (remaining <= 0 || remaining > upNextLeadIn(duration)) return;

    const following = state.videos.find(item => item.id === plan.next_id);
    if (following) showUpNext(following);
  }

  function showUpNext(video) {
    el.upNextTitle.textContent = video.title || video.name;
    const code = episodeCode(video);
    const parts = [];
    if (code) parts.push(code);
    if (video.episode_title) parts.push(video.episode_title);
    el.upNextSub.textContent = parts.join(' \u00b7 ');

    el.upNextStill.src = API.thumbnail + '?id=' + encodeURIComponent(video.id);
    el.upNext.dataset.videoId = video.id;
    el.upNext.classList.remove('hidden');
    renderUpNextCountdown();

    clearInterval(state.upNextTimer);
    state.upNextTimer = setInterval(renderUpNextCountdown, 500);
  }

  function renderUpNextCountdown() {
    const duration = displayDuration();
    const remaining = duration ? Math.max(0, Math.round(duration - displayTime())) : 0;
    state.upNextRemaining = remaining;
    el.upNextCountdown.textContent = remaining > 0 ? 'in ' + remaining + 's' : 'now';
  }

  function cancelUpNext() {
    clearInterval(state.upNextTimer);
    state.upNextTimer = null;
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
    cancelUpNext();
    if (id) openVideo(id);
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
    cancelUpNext();
    startSubtitleTicker();
    state.qualities = Array.isArray(plan.qualities) ? plan.qualities : [];
    if (plan.quality) state.quality = plan.quality;
    const current = state.videos.find(item => item.id === plan.id);
    state.trackScope = (current && (current.series_id || current.id)) || plan.id;

    el.osdTitle.textContent = plan.title || '';
    const detail = describeQuality(plan);
    el.osdBadge.textContent = detail ? plan.badge + ' \u00b7 ' + detail : plan.badge || '';
    el.osdBadge.title = describePipeline(plan);
    updateQualityLabel();
    renderQualityMenu();
    syncAudioButton(plan);
    syncEpisodeButtons(plan);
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
    loadSource(startTime, true);

    if (startTime > 0 && typeof startAt !== 'number') {
      showToast('Resuming at ' + formatTime(startTime), 3000);
    }

    updateMediaSession(plan);
    updateOSD();
    showOSD();
    if (fresh) autoSelectAudio(plan);
  }

  // Where a restarted pipe will really begin. Send the requested time as-is:
  // snapping it onto a keyframe makes ffmpeg rewind a whole GOP. Ask only where
  // it will land, so the clock and subtitles match the stream. A forward
  // landing is a verified entry point, so that one is safe to send instead.
  async function resolveLanding(plan, target, forward, signal) {
    let landing = target;
    let ss = target.toFixed(2);
    if (target > 0 && plan.exact_seek === false) {
      try {
        const point = await getJSON(API.seekpoint + '?id=' + encodeURIComponent(plan.id) +
          '&t=' + target.toFixed(2) + '&quality=' + encodeURIComponent(state.quality) +
          (forward ? '&dir=forward' : ''), signal);
        if (typeof point.start === 'number') {
          landing = point.start;
          if (forward && landing > target) ss = landing.toFixed(3);
        }
      } catch (err) { /* fall back to the requested time */ }
    }
    return { landing: landing, ss: ss };
  }

  function streamUrl(plan, ss) {
    const separator = plan.url.indexOf('?') === -1 ? '?' : '&';
    return plan.url + separator + 'ss=' + ss;
  }

  function beginPlayback(video, operation) {
    playerSession.once(operation, video, 'loadedmetadata', () => {
      if (state.transport !== 'classic' && playerSession.target > 0) {
        video.currentTime = playerSession.target;
      }
    });
    playerSession.once(operation, video, 'playing', () => { state.restartAt = null; });
    video.load();
    const started = video.play();
    if (started && started.catch) {
      // Auto-advance calls play() without a fresh gesture, which a browser may
      // refuse. Say so rather than leaving a black screen.
      started.catch(() => {
        if (!playerSession.current(operation)) return;
        showOSD(true);
        showToast('Press play to start', 4000);
      });
    }
  }

  // --- MediaSource transport -------------------------------------------
  //
  // A piped fMP4 handed straight to <video src> has no timeline the browser
  // can seek within: every seek restarts ffmpeg and the clock is faked with
  // state.offset. Feeding the same pipe through MediaSource gives the browser
  // absolute timestamps, so a seek inside the buffer is instant and a stream
  // copy can start at the keyframe before the target while the browser
  // decodes up to the exact frame. Anything that goes wrong drops back to the
  // plain <video src> path for the rest of that playback.
  const MSE_AHEAD_MAX = 90;      // stop pulling once this much is buffered ahead
  const MSE_AHEAD_RESUME = 30;   // pull again when the reserve falls to this
  const MSE_BEHIND_KEEP = 30;    // seconds kept behind the playhead for back-seeks
  const MSE_POLL_MS = 500;
  const MSE_QUEUE_MAX = 8;

  const mse = {
    source: null, buffer: null, objectUrl: null, reader: null,
    queue: [], serial: 0, plan: null, quotaRetries: 0, lastData: 0
  };

  // A stream that ends right after the last reconnect is failing, not idling.
  const RECONNECT_QUICK_MS = 5000;
  const RECONNECT_QUICK_MAX = 3;
  const STALL_WATCH_MS = 10000;
  const reconnect = { last: 0, quick: 0 };

  function streamMayReconnect() {
    const now = Date.now();
    reconnect.quick = now - reconnect.last < RECONNECT_QUICK_MS ? reconnect.quick + 1 : 0;
    reconnect.last = now;
    return reconnect.quick < RECONNECT_QUICK_MAX;
  }

  function transportPreference() {
    try { return localStorage.getItem('litejelly_transport') || 'auto'; }
    catch (err) { return 'auto'; }
  }

  function mseSupported(plan) {
    if (!plan || !plan.mime || plan.native_seek) return false;
    if (state.mseFailures >= 2 || transportPreference() === 'classic') return false;
    if (!window.MediaSource || typeof MediaSource.isTypeSupported !== 'function') return false;
    if (!window.fetch || !window.ReadableStream || !window.URL || !URL.createObjectURL) return false;
    try { return MediaSource.isTypeSupported(plan.mime); } catch (err) { return false; }
  }

  function mseActive() {
    return state.transport === 'mse' && !!mse.buffer && !!mse.source &&
      mse.source.readyState === 'open';
  }

  function bufferedRangeAt(time) {
    const ranges = el.video.buffered;
    for (let i = 0; i < ranges.length; i++) {
      if (ranges.start(i) <= time + 0.5 && ranges.end(i) >= time - 0.5) {
        return { start: ranges.start(i), end: ranges.end(i) };
      }
    }
    return null;
  }

  function mseBufferedAhead() {
    const range = bufferedRangeAt(el.video.currentTime);
    return range ? range.end - el.video.currentTime : 0;
  }

  function mseIsBuffered(time) {
    const ranges = el.video.buffered;
    for (let i = 0; i < ranges.length; i++) {
      // Some runway after the target, or the seek stalls immediately.
      if (ranges.start(i) <= time + 0.1 && ranges.end(i) >= time + 1) return true;
    }
    return false;
  }

  function mseTeardown() {
    playerSession.cancel('stream');
    mse.serial++;
    if (mse.reader) { try { mse.reader.cancel(); } catch (err) { /* already closed */ } }
    mse.reader = null;
    mse.queue = [];
    if (mse.buffer) {
      mse.buffer.removeEventListener('updateend', mseFlush);
      mse.buffer.removeEventListener('error', mseOnBufferError);
    }
    if (mse.objectUrl) { try { URL.revokeObjectURL(mse.objectUrl); } catch (err) { /* ignore */ } }
    mse.source = null;
    mse.buffer = null;
    mse.objectUrl = null;
    mse.plan = null;
    mse.quotaRetries = 0;
  }

  function mseOpen(plan, point, target) {
    mseTeardown();
    const serial = mse.serial;
    const source = new MediaSource();
    mse.source = source;
    mse.plan = plan;
    mse.objectUrl = URL.createObjectURL(source);
    source.addEventListener('sourceopen', () => {
      if (serial !== mse.serial) return;
      let buffer;
      try {
        buffer = source.addSourceBuffer(plan.mime);
        if (plan.duration > 0) source.duration = plan.duration;
      } catch (err) {
        mseFallback('MediaSource refused ' + plan.mime, target);
        return;
      }
      mse.buffer = buffer;
      buffer.addEventListener('updateend', mseFlush);
      buffer.addEventListener('error', mseOnBufferError);
      msePump(point, target);
    }, { once: true });
    el.video.src = mse.objectUrl;
  }

  function mseIdle(buffer, operation) {
    if (!buffer.updating) return Promise.resolve();
    return new Promise(done => {
      const finish = () => { buffer.removeEventListener('updateend', finish); done(); };
      buffer.addEventListener('updateend', finish, { once: true });
      operation.cleanups.push(finish);
    });
  }

  function sleep(ms) {
    return new Promise(done => setTimeout(done, ms));
  }

  async function msePump(point, target) {
    const buffer = mse.buffer;
    const plan = mse.plan;
    if (!buffer || !plan) return;
    const operation = playerSession.next('stream');
    const serial = ++mse.serial;
    mse.lastData = Date.now();
    if (mse.reader) { try { mse.reader.cancel(); } catch (err) { /* already closed */ } }
    mse.reader = null;
    mse.queue = [];

    await mseIdle(buffer, operation);
    if (serial !== mse.serial) return;
    try {
      // abort() drops any half-parsed box from the previous stream; the new
      // one starts with its own init segment.
      buffer.abort();
      buffer.timestampOffset = point.landing;
    } catch (err) {
      mseFallback('SourceBuffer reset failed: ' + err.name, target);
      return;
    }

    let response;
    try {
      response = await fetch(streamUrl(plan, point.ss), { cache: 'no-store', signal: operation.signal });
      if (!response.ok || !response.body) throw new Error('HTTP ' + response.status);
    } catch (err) {
      if (serial !== mse.serial) return;
      mseFallback('stream request failed: ' + err.message, target);
      return;
    }
    if (serial !== mse.serial) {
      try { response.body.cancel(); } catch (err) { /* ignore */ }
      return;
    }
    const reader = response.body.getReader();
    mse.reader = reader;

    for (;;) {
      // Backpressure: with enough buffered ahead, stop pulling. The socket
      // fills, ffmpeg blocks on its pipe and the server stops spending CPU.
      if (mseBufferedAhead() > MSE_AHEAD_MAX) {
        while (serial === mse.serial && mseBufferedAhead() > MSE_AHEAD_RESUME) {
          await sleep(MSE_POLL_MS);
        }
      }
      while (serial === mse.serial && mse.queue.length >= MSE_QUEUE_MAX) {
        await sleep(50);
      }
      if (serial !== mse.serial) return;

      let result;
      try {
        result = await reader.read();
      } catch (err) {
        result = { done: true };
      }
      if (serial !== mse.serial) return;
      if (result.done) break;
      mse.lastData = Date.now();
      mse.queue.push(result.value);
      mseFlush();
    }
    mse.reader = null;
    mseOnStreamEnd(serial);
  }

  function mseFlush() {
    const buffer = mse.buffer;
    if (!buffer || buffer.updating || !mseActive()) return;
    const now = el.video.currentTime;
    const ranges = el.video.buffered;
    if (ranges.length && ranges.start(0) < now - MSE_BEHIND_KEEP - 10) {
      try {
        buffer.remove(0, now - MSE_BEHIND_KEEP);
        return;
      } catch (err) { /* fall through and keep appending */ }
    }
    if (!mse.queue.length) return;
    const chunk = mse.queue.shift();
    try {
      buffer.appendBuffer(chunk);
      mse.quotaRetries = 0;
    } catch (err) {
      if (err && err.name === 'QuotaExceededError' && mse.quotaRetries < 3) {
        mse.quotaRetries++;
        mse.queue.unshift(chunk);
        mseEvict(now);
        return;
      }
      mseFallback('append failed: ' + (err && err.name), displayTime());
    }
  }

  // Free whatever is furthest from the playhead; updateend retries the append.
  function mseEvict(now) {
    const buffer = mse.buffer;
    const ranges = el.video.buffered;
    if (!buffer || !ranges.length) return;
    const last = ranges.end(ranges.length - 1);
    try {
      if (last > now + MSE_AHEAD_MAX + 30) {
        buffer.remove(now + MSE_AHEAD_MAX + 30, Infinity);
      } else if (ranges.start(0) < now - 5) {
        buffer.remove(0, now - 5);
      } else {
        mseFallback('buffer quota exhausted', displayTime());
      }
    } catch (err) {
      mseFallback('eviction failed: ' + (err && err.name), displayTime());
    }
  }

  function mseOnStreamEnd(serial) {
    const finish = () => {
      if (serial !== mse.serial || !mseActive()) return;
      if (mse.queue.length || mse.buffer.updating) { setTimeout(finish, 100); return; }
      const duration = displayDuration();
      const range = bufferedRangeAt(el.video.currentTime);
      const end = range ? range.end : 0;
      if (!duration || end >= duration - 2) {
        try { mse.source.endOfStream(); } catch (err) { /* already ended */ }
        return;
      }
      // The pipe stopped short (ffmpeg exited, the server timed out an idle
      // pipe, a network blip): pick up where the data ends, every time. Only a
      // stream that keeps dying at once is given up on.
      if (end > 0 && streamMayReconnect()) {
        resolveLanding(mse.plan, end, false).then(point => {
          if (serial === mse.serial && mseActive()) msePump(point, end);
        });
      } else {
        mseFallback('stream keeps ending early', displayTime());
      }
    };
    finish();
  }

  // A silent connection raises no error, so waiting with nothing buffered and
  // nothing arriving is the only sign of it.
  function watchStall() {
    if (state.transport !== 'mse' || !playerSession.active) return;
    clearTimeout(state.stallTimer);
    state.stallTimer = setTimeout(checkStall, STALL_WATCH_MS);
  }

  function checkStall() {
    state.stallTimer = null;
    const plan = state.playback;
    if (!plan || !mseActive() || el.video.paused || el.video.seeking) return;
    if (mseBufferedAhead() > 0.5) return;
    if (Date.now() - mse.lastData < STALL_WATCH_MS) { watchStall(); return; }
    const target = displayTime();
    const operation = playerSession.next('source');
    resolveLanding(plan, target, false, operation.signal).then(point => {
      if (!playerSession.current(operation) || !mseActive()) return;
      msePump(point, target);
    }).catch(() => {});
  }

  function mseOnBufferError() {
    mseFallback('SourceBuffer error', displayTime());
  }

  function mseFallback(reason, resumeAt) {
    if (state.transport !== 'mse') return;
    const plan = state.playback;
    state.mseFailures++;
    mseTeardown();
    state.transport = 'classic';
    if (window.console && console.warn) console.warn('MediaSource fallback: ' + reason);
    showToast('Switched to classic streaming', 3000);
    if (!plan) return;
    const operation = playerSession.next('source');
    classicLoad(resumeAt, false, operation).then(() => {
      if (state.playback === plan) {
        el.osdBadge.title = describePipeline(plan) + '\n' + describeTransport();
      }
    });
  }

  async function mseLoad(target, initial, forward, operation) {
    const plan = state.playback;
    const video = el.video;
    state.offset = 0;
    if (!initial && mseActive()) {
      if (mseIsBuffered(target)) {
        video.currentTime = target;
        return;
      }
      const point = await resolveLanding(plan, target, forward, operation.signal);
      if (!playerSession.current(operation) || state.playback !== plan || !mseActive()) return;
      // The browser waits at the target until data covering it arrives, and
      // decodes from the keyframe before it on its own.
      video.currentTime = target;
      msePump(point, target);
      return;
    }
    const point = await resolveLanding(plan, target, forward, operation.signal);
    if (!playerSession.current(operation) || state.playback !== plan) return;
    mseOpen(plan, point, target);
    beginPlayback(video, operation);
    attachSubtitleTracks();
  }

  async function classicLoad(target, forward, operation) {
    const plan = state.playback;
    const video = el.video;
    const point = await resolveLanding(plan, target, forward, operation.signal);
    if (!playerSession.current(operation) || state.playback !== plan) return;
    state.offset = point.landing;
    video.src = streamUrl(plan, point.ss);
    beginPlayback(video, operation);
    attachSubtitleTracks();
  }

  function describeTransport() {
    if (state.transport === 'mse') return 'Delivery: buffered stream (seeks inside the buffer are instant)';
    if (state.transport === 'classic') return 'Delivery: classic stream (each seek restarts the pipe)';
    return 'Delivery: direct file';
  }

  async function loadSource(time, initial, forward) {
    const plan = state.playback;
    if (!plan) return;
    const video = el.video;
    const target = Math.max(0, time || 0);
    const operation = playerSession.next('source');

    if (plan.native_seek) {
      state.offset = 0;
      if (!initial) {
        video.currentTime = target;
        return;
      }
      mseTeardown();
      state.transport = 'direct';
      video.src = plan.url;
      beginPlayback(video, operation);
      attachSubtitleTracks();
    } else {
      if (initial) {
        mseTeardown();
        reconnect.last = 0;
        reconnect.quick = 0;
        state.transport = mseSupported(plan) ? 'mse' : 'classic';
      }
      if (state.transport === 'mse') await mseLoad(target, initial, forward, operation);
      else await classicLoad(target, forward, operation);
    }
    if (initial && state.playback === plan) {
      el.osdBadge.title = describePipeline(plan) + '\n' + describeTransport();
    }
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

  function seekBy(delta) {
    const base = state.pendingSeek !== null ? state.pendingSeek : displayTime();
    seekTo(base + delta);
    showToast((delta > 0 ? '+' : '') + delta + 's', 900);
  }

  function togglePlayPause() {
    if (el.video.paused) {
      const started = el.video.play();
      if (started && started.catch) started.catch(() => {});
    } else {
      el.video.pause();
    }
  }

  function showPlayerView() {
    state.view = 'PLAYER';
    el.library.classList.add('hidden');
    el.player.classList.remove('hidden');
    document.body.classList.add('playing');
    if (!history.state || history.state.view !== 'PLAYER') {
      history.pushState({ view: 'PLAYER' }, '');
    }
  }

  function exitPlayer(skipHistory) {
    cancelUpNext();
    cancelSkipRetry();
    resetTrickplay();
    hideScrubPreview();
    el.skipSegment.classList.add('hidden');
    state.skipSegment = null;
    saveProgress(true);
    playerSession.end();
    clearTimeout(state.seekTimer);
    state.pendingSeek = null;

    const video = el.video;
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
    state.view = 'LIBRARY';
    el.player.classList.add('hidden');
    el.player.classList.remove('idle');
    el.library.classList.remove('hidden');
    el.buffering.classList.add('hidden');
    document.body.classList.remove('playing');
    hideOSD();
    closeMenus();
    releaseWakeLock();
    renderGrid();
    // The resume rail is built server-side, so refresh it rather than guessing.
    loadLibrary({ silent: true });

    if (!skipHistory && history.state && history.state.view === 'PLAYER') {
      history.back();
    }
  }

  // --- Subtitles -------------------------------------------------------
  function clearSubtitleTracks() {
    Object.keys(playerSession.operations).forEach(kind => {
      if (kind.indexOf('subtitle:') === 0) playerSession.cancel(kind);
    });
    $$('track', el.video).forEach(track => track.remove());
    state.subtitleSignature = null;
    state.lastCueKey = null;
    el.subtitleLayer.replaceChildren();
  }

  /* Ten times a second is far finer than a viewer can notice and costs a
     binary search each time, so it can run for the whole film. */
  function startSubtitleTicker() {
    if (state.subtitleTimer) return;
    state.subtitleTimer = setInterval(renderSubtitleFrame, 100);
  }

  /* Where the cues sit, measured against the picture rather than the screen.
   *
   * object-fit: contain letterboxes anything wider than the screen, and a cue
   * placed a fixed distance from the screen edge then lands in the black bar
   * - measured on a 1920x816 file at 1280x720: 30 of the cue's 50px were
   * below the picture. Fill crops rather than letterboxes, so it has no bar.
   * Raised clears the control dock, which covers the screen edge whatever
   * shape the picture is, so that one never drops below 20% of the screen.
   */
  function placeSubtitleLayer() {
    const video = el.video;
    const box = video.getBoundingClientRect();
    if (!box.height) return;
    let inset = 0;
    let pictureHeight = box.height;
    if (state.aspect === 'contain' && video.videoWidth && video.videoHeight) {
      const scale = Math.min(box.width / video.videoWidth, box.height / video.videoHeight);
      pictureHeight = video.videoHeight * scale;
      inset = Math.max(0, (box.height - pictureHeight) / 2);
    }
    const rest = inset + pictureHeight * 0.08;
    const raised = Math.max(box.height * 0.2, rest);
    el.subtitleLayer.style.setProperty('--subtitle-rest', Math.round(rest) + 'px');
    el.subtitleLayer.style.setProperty('--subtitle-raised', Math.round(raised) + 'px');
  }

  function stopSubtitleTicker() {
    clearInterval(state.subtitleTimer);
    state.subtitleTimer = null;
  }

  /* Cues are fetched once, in the file's own timeline.
   *
   * They used to be re-based by the server for whatever time the pipe had
   * restarted at, so every seek refetched the whole file. Measured: one
   * aborted fetch leaves the track in readyState ERROR with zero cues, and
   * nothing retried it, so subtitles stayed gone for the rest of the film
   * and toggling them off and on could not bring them back. displayTime()
   * is already absolute on every transport, so one copy serves the whole
   * playback and a restart no longer touches the network.
   */
  function subtitleSignature(plan) {
    return plan.id + '\u0001' + state.subtitleTracks.map(track => track.id).join(',');
  }

  function attachSubtitleTracks() {
    const plan = state.playback;
    if (!plan) return;

    // A restart calls video.load(), which can reset the modes, but the cues
    // themselves survive. Re-apply rather than refetch.
    if (state.subtitleSignature === subtitleSignature(plan) && $$('track', el.video).length) {
      applyActiveSubtitle();
      return;
    }

    clearSubtitleTracks();
    state.subtitleSignature = subtitleSignature(plan);
    state.subtitleTracks.forEach(track => {
      if (!track.burn_in_only) addSubtitleTrack(plan, track, 0);
    });

    applyActiveSubtitle();
  }

  const SUBTITLE_RETRIES = [2000, 6000, 15000];

  function addSubtitleTrack(plan, track, attempt) {
    const operation = playerSession.next('subtitle:' + track.id);
    const element = document.createElement('track');
    element.kind = 'subtitles';
    element.label = track.label;
    if (track.language) element.srclang = track.language;
    element.src = API.subtitle + '?id=' + encodeURIComponent(plan.id) +
      '&track=' + encodeURIComponent(track.id) +
      (attempt ? '&retry=' + attempt : '');
    element.dataset.trackId = track.id;
    element.addEventListener('load', () => {
      if (playerSession.current(operation)) applyActiveSubtitle();
    });
    element.addEventListener('error', () => {
      if (!playerSession.current(operation)) return;
      // A failed track stays empty for good, so replace the element instead
      // of re-enabling a dead one.
      const signature = state.subtitleSignature;
      element.remove();
      if (attempt >= SUBTITLE_RETRIES.length) {
        if (state.activeSubtitle === track.id) {
          showToast('Could not load ' + track.label + ' subtitles', 4000);
        }
        return;
      }
      const retry = setTimeout(() => {
        if (!playerSession.current(operation) || state.subtitleSignature !== signature) return;
        // A rebuild may have replaced this track while the retry was waiting.
        const already = $$('track', el.video)
          .some(node => node.dataset.trackId === track.id);
        if (already) return;
        addSubtitleTrack(plan, track, attempt + 1);
        applyActiveSubtitle();
      }, SUBTITLE_RETRIES[attempt]);
      operation.cleanups.push(() => clearTimeout(retry));
    });
    el.video.appendChild(element);
  }

  function applyActiveSubtitle() {
    const elements = $$('track', el.video);
    const textTracks = el.video.textTracks;
    for (let i = 0; i < textTracks.length; i++) {
      const track = textTracks[i];
      const id = elements[i] ? elements[i].dataset.trackId : null;
      // 'hidden' parses the cues but suppresses the browser's own rendering,
      // which cannot be positioned above the control dock and cannot be
      // shifted by the delay control.
      track.mode = id === state.activeSubtitle ? 'hidden' : 'disabled';
    }
    state.lastCueKey = null;
    renderSubtitleFrame();
  }

  function activeSubtitleTrack() {
    const tracks = el.video.textTracks;
    for (let i = 0; i < tracks.length; i++) {
      if (tracks[i].mode === 'hidden') return tracks[i];
    }
    return null;
  }

  /* Cues are chosen here instead of by the browser.
   *
   * Letting 'cuechange' drive it would pin subtitles to the video clock, and
   * the delay could then only be changed by refetching the whole file from
   * the server. Polling the cue list costs nothing and makes the offset
   * adjustable a millisecond at a time.
   */
  function renderSubtitleFrame() {
    const track = activeSubtitleTrack();
    const cues = track && track.cues;
    if (!cues || !cues.length) {
      if (state.lastCueKey !== '') {
        state.lastCueKey = '';
        el.subtitleLayer.replaceChildren();
      }
      return;
    }
    paintCues(cuesAt(cues, displayTime() - state.subtitleOffset / 1000));
  }

  function cuesAt(cues, at) {
    // Cue lists run to thousands of entries and this is polled, so find the
    // last cue that has started by binary search.
    let low = 0;
    let high = cues.length - 1;
    let index = -1;
    while (low <= high) {
      const mid = (low + high) >> 1;
      if (cues[mid].startTime <= at) {
        index = mid;
        low = mid + 1;
      } else {
        high = mid - 1;
      }
    }
    const found = [];
    // A few cues back as well, because overlapping ones start out of order.
    for (let i = Math.max(0, index - 8); i <= index; i++) {
      const cue = cues[i];
      if (cue && cue.startTime <= at && cue.endTime > at) found.push(cue);
    }
    return found;
  }

  function paintCues(cues) {
    let key = '';
    for (let i = 0; i < cues.length; i++) {
      key += cues[i].startTime + '\u0001' + cues[i].text + '\u0002';
    }
    if (key === state.lastCueKey) return;
    state.lastCueKey = key;

    const fragment = document.createDocumentFragment();
    for (let i = 0; i < cues.length; i++) {
      const line = document.createElement('div');
      line.className = 'subtitle-cue';
      if (typeof cues[i].getCueAsHTML === 'function') {
        line.appendChild(cues[i].getCueAsHTML());
      } else {
        line.textContent = cues[i].text;
      }
      fragment.appendChild(line);
    }
    el.subtitleLayer.replaceChildren(fragment);
  }

  /* Track choices belong to a show, not to the whole library.
   *
   * They used to be one global setting, so turning subtitles off for a film
   * left them off everywhere, silently. They are now remembered per series,
   * which is where carrying them forward is actually wanted - the dub on
   * episode 1 is the dub on episode 2 - and both menus say so and offer a
   * reset. A language is stored rather than a track number because the same
   * dub is rarely the same stream in every file.
   */
  const TRACK_PREF_KEY = 'litejelly_tracks';
  const TRACK_PREF_LIMIT = 60;
  const DEFAULT_SUBTITLE_LANGUAGE = 'en';

  function readTrackPrefs() {
    try {
      const raw = localStorage.getItem(TRACK_PREF_KEY);
      const parsed = raw ? JSON.parse(raw) : null;
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (err) {
      return {};
    }
  }

  function trackPref() {
    return (state.trackScope && readTrackPrefs()[state.trackScope]) || null;
  }

  function writeTrackPref(patch) {
    if (!state.trackScope) return;
    const all = readTrackPrefs();
    const keys = Object.keys(all);
    // Oldest first: a library browsed for years should not grow without end.
    if (keys.length >= TRACK_PREF_LIMIT && !all[state.trackScope]) {
      delete all[keys[0]];
    }
    all[state.trackScope] = Object.assign({}, all[state.trackScope], patch);
    store(TRACK_PREF_KEY, JSON.stringify(all));
  }

  function forgetTrackPref() {
    const all = readTrackPrefs();
    delete all[state.trackScope];
    store(TRACK_PREF_KEY, JSON.stringify(all));
  }

  function trackScopeLabel() {
    const video = state.videos.find(item => item.id === (state.playback && state.playback.id));
    return (video && (video.title || video.name)) || 'this title';
  }

  // A note naming what is remembered, and a way to drop it.
  function appendPrefNote(menu, remembered) {
    if (!remembered) return;
    const note = document.createElement('div');
    note.className = 'popup-note';

    const line = document.createElement('div');
    line.textContent = 'Kept for ' + trackScopeLabel() + '.';
    note.appendChild(line);

    const reset = document.createElement('button');
    reset.type = 'button';
    reset.className = 'popup-reset';
    reset.setAttribute('role', 'menuitem');
    reset.dataset.role = 'reset';
    reset.textContent = 'Use the file\u2019s own tracks';
    note.appendChild(reset);
    menu.appendChild(note);
  }

  function preferredSubtitle(tracks) {
    const usable = tracks.filter(track => !track.burn_in_only);
    if (!usable.length) return 'off';

    const pref = trackPref();
    const saved = (pref && pref.subtitle) || DEFAULT_SUBTITLE_LANGUAGE;
    if (saved === 'off') return 'off';

    const sameLanguage = usable.filter(track =>
      (track.language || '').toLowerCase() === saved.toLowerCase());
    const notForced = list => list.filter(track => !track.forced);

    const choice = notForced(sameLanguage)[0] || sameLanguage[0] ||
      notForced(usable)[0] || usable[0];
    return choice ? choice.id : 'off';
  }

  function buildSubtitleMenu(plan, autoSelect) {
    state.subtitleTracks = Array.isArray(plan.subtitles) ? plan.subtitles : [];
    // Only a different file needs the old cues thrown away. Clearing on every
    // restart is what forced them to be fetched again.
    if (state.subtitleSignature && state.subtitleSignature !== subtitleSignature(plan)) {
      clearSubtitleTracks();
    }

    if (autoSelect) {
      state.activeSubtitle = preferredSubtitle(state.subtitleTracks);
    }

    // Attaching happens in loadSource, once the stream's start time is known.
    // Doing it here as well fetched every track twice, and the first copy was
    // built for offset 0, so a resumed film showed the opening subtitles over
    // the middle of the picture until the correct copy arrived.

    syncSubtitleButton();
    renderSubtitleMenu();
  }

  function syncSubtitleButton() {
    const count = state.subtitleTracks.length;
    el.btnSubtitles.classList.toggle('unavailable', count === 0);
    el.btnSubtitles.setAttribute('aria-label',
      count ? 'Subtitles, ' + count + ' available' : 'No subtitles available');
  }

  function renderSubtitleMenu() {
    const menu = el.subtitleMenu;
    menu.replaceChildren();
    updateSubtitleLabel();

    const heading = document.createElement('div');
    heading.className = 'popup-heading';
    heading.textContent = 'Subtitles';
    menu.appendChild(heading);

    const makeItem = (id, label, detail) => {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'popup-item';
      item.setAttribute('role', 'menuitemradio');
      item.setAttribute('aria-checked', String(state.activeSubtitle === id));
      item.dataset.trackId = id;

      const text = document.createElement('span');
      text.className = 'popup-item-label';
      text.textContent = label;
      item.appendChild(text);

      if (detail) {
        const hint = document.createElement('span');
        hint.className = 'popup-item-hint';
        hint.textContent = detail;
        item.appendChild(hint);
      }
      menu.appendChild(item);
    };

    makeItem('off', 'Off', '');

    if (!state.subtitleTracks.length) {
      const empty = document.createElement('div');
      empty.className = 'popup-empty';
      empty.textContent = 'No subtitle tracks found for this file.';
      menu.appendChild(empty);
    } else {
      state.subtitleTracks.forEach(track => {
        const detail = track.burn_in_only
          ? 'Image, needs re-encode'
          : (track.kind === 'external' ? 'File' : 'Embedded');
        makeItem(track.id, track.label, detail);
      });

      const pref = trackPref();
      appendPrefNote(menu, pref && pref.subtitle);
    }

    // Offered even when the list is empty, which is exactly when a file with
    // no subtitles at all needs one.
    appendSubtitleSources(menu);
  }

  function appendSubtitleSources(menu) {
    const action = (role, label, detail) => {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'popup-item';
      item.setAttribute('role', 'menuitem');
      item.dataset.role = role;

      const text = document.createElement('span');
      text.className = 'popup-item-label';
      text.textContent = label;
      item.appendChild(text);

      const hint = document.createElement('span');
      hint.className = 'popup-item-hint';
      hint.textContent = detail;
      item.appendChild(hint);
      menu.appendChild(item);
    };

    const divider = document.createElement('div');
    divider.className = 'popup-divider';
    menu.appendChild(divider);
    action('upload', 'Add a subtitle file\u2026', 'From this device');
    action('search', 'Search OpenSubtitles\u2026', 'Needs an account');
  }

  /* The button reports the chosen track, not the word "Subtitles".
   *
   * Track names come from the file and can be a whole sentence, so cut them
   * to something that fits beside the icon. The full name stays in the
   * tooltip and in the menu.
   */
  function updateSubtitleLabel() {
    if (!el.subtitleLabel) return;
    let full;
    if (!state.subtitleTracks.length) full = 'None';
    else if (state.activeSubtitle === 'off') full = 'Off';
    else {
      const active = state.subtitleTracks.find(
        item => item.id === state.activeSubtitle);
      full = active ? active.label : 'Off';
    }
    el.subtitleLabel.textContent = trimLabel(full, 10);
    el.btnSubtitles.title = 'Subtitles: ' + full;
  }

  function trimLabel(text, limit) {
    const value = String(text || '');
    return value.length > limit
      ? value.slice(0, limit - 1).replace(/\s+$/, '') + '\u2026'
      : value;
  }

  /* Adding a subtitle without disturbing what is playing.
   *
   * The file is sent as base64 in a JSON body rather than as multipart, so the
   * server can hand the bytes straight to the decoder that already copes with
   * cp1252 and utf-16 files. Reading it as text here would have to guess the
   * encoding in the browser instead, and get it wrong on exactly the files
   * that need it most.
   */
  const MAX_SUBTITLE_UPLOAD = 2 * 1024 * 1024;

  function pickSubtitleFile() {
    if (!el.subtitleFile || !state.playback) return;
    closeSubtitleMenu();
    // Cleared so that choosing the same file twice still raises a change.
    el.subtitleFile.value = '';
    el.subtitleFile._generation = playerSession.generation;
    el.subtitleFile.click();
  }

  function onSubtitleFileChosen() {
    const file = el.subtitleFile.files && el.subtitleFile.files[0];
    if (!file) return;
    const generation = el.subtitleFile._generation == null
      ? playerSession.generation : el.subtitleFile._generation;
    const plan = state.playback;
    if (file.size > MAX_SUBTITLE_UPLOAD) {
      showToast('Subtitle files are limited to 2 MB', 4000);
      return;
    }
    const reader = new FileReader();
    reader.onerror = () => showToast('Could not read that file', 4000);
    reader.onload = () => {
      if (playerSession.active && generation === playerSession.generation) {
        uploadSubtitle(file.name, reader.result, plan);
      }
    };
    reader.readAsArrayBuffer(file);
  }

  function base64Of(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = '';
    // Applied in slices: one spread of a megabyte-long array overflows the
    // call stack in every engine we target.
    for (let i = 0; i < bytes.length; i += 0x8000) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return btoa(binary);
  }

  async function uploadSubtitle(name, buffer, plan) {
    if (!plan) return;
    const operation = playerSession.next('subtitle-source');
    showToast('Adding ' + name + '\u2026', 4000);
    let response;
    try {
      response = await postJSON(API.subtitleUpload, {
        id: plan.id,
        name: name,
        data: base64Of(buffer)
      }, operation.signal);
    } catch (err) {
      if (!playerSession.current(operation)) return;
      showToast('Could not reach the server', 4000);
      return;
    }

    if (!playerSession.current(operation)) return;
    if (response.status === 401 || response.status === 403) {
      // Writing into a media folder takes an account, and the player has none.
      showToast('Sign in on the admin page to add subtitles', 5000);
      return;
    }
    let body = null;
    try { body = await response.json(); } catch (err) { /* reported below */ }
    if (!playerSession.current(operation)) return;
    if (!response.ok || !body || !body.ok) {
      showToast((body && body.error) || 'Could not add that subtitle', 5000);
      return;
    }

    adoptSubtitleTracks(plan, body.subtitles, body.track);
    showToast('Subtitle added', 2500);
  }

  /* A new sidecar renumbers the ext: ids, so the whole list is replaced and
   * the tracks are rebuilt rather than patched. */
  function adoptSubtitleTracks(plan, tracks, selectId) {
    if (!state.playback || state.playback.id !== plan.id || !Array.isArray(tracks)) return;
    state.playback.subtitles = tracks;
    state.subtitleTracks = tracks;
    clearSubtitleTracks();
    if (selectId) state.activeSubtitle = selectId;
    attachSubtitleTracks();
    renderSubtitleMenu();
    syncSubtitleButton();
  }

  /* Searching OpenSubtitles from the player.
   *
   * Results are listed rather than guessed at: the top hit for a film is
   * often for a different cut, and the release name is the only way to tell.
   * Nothing is downloaded until one is picked, because downloads are what the
   * daily quota counts.
   */
  const SUBTITLE_LANGUAGES = [
    ['en', 'English'], ['hi', 'Hindi'], ['es', 'Spanish'], ['fr', 'French'],
    ['de', 'German'], ['it', 'Italian'], ['pt', 'Portuguese'], ['ru', 'Russian'],
    ['ja', 'Japanese'], ['ko', 'Korean'], ['zh', 'Chinese'], ['ar', 'Arabic'],
    ['ta', 'Tamil'], ['te', 'Telugu'], ['bn', 'Bengali'], ['nl', 'Dutch']
  ];

  function openSubtitleSearch() {
    if (!state.playback) return;
    closeSubtitleMenu();
    const pref = trackPref();
    state.searchLanguage = state.searchLanguage ||
      (pref && pref.subtitle && pref.subtitle !== 'off' && pref.subtitle !== 'on'
        ? pref.subtitle : DEFAULT_SUBTITLE_LANGUAGE);
    el.searchTitle.textContent = state.playback.title || '';
    el.searchQuery.value = state.playback.title || '';
    renderSearchLanguages();
    el.searchResults.replaceChildren();
    el.searchStatus.textContent = '';
    el.searchPanel.classList.remove('hidden');
    el.searchQuery.focus();
    runSubtitleSearch();
  }

  function closeSubtitleSearch() {
    playerSession.cancel('subtitle-search');
    playerSession.cancel('subtitle-source');
    el.searchPanel.classList.add('hidden');
  }

  function renderSearchLanguages() {
    const select = el.searchLanguage;
    select.replaceChildren();
    SUBTITLE_LANGUAGES.forEach(pair => {
      const option = document.createElement('option');
      option.value = pair[0];
      option.textContent = pair[1];
      if (pair[0] === state.searchLanguage) option.selected = true;
      select.appendChild(option);
    });
  }

  async function runSubtitleSearch() {
    const plan = state.playback;
    if (!plan) return;
    const operation = playerSession.next('subtitle-search');
    state.searchLanguage = el.searchLanguage.value || DEFAULT_SUBTITLE_LANGUAGE;
    el.searchResults.replaceChildren();
    el.searchStatus.textContent = 'Searching\u2026';

    const url = API.subtitleSearch + '?id=' + encodeURIComponent(plan.id) +
      '&language=' + encodeURIComponent(state.searchLanguage) +
      '&q=' + encodeURIComponent(el.searchQuery.value || '');
    let body;
    try {
      const response = await fetch(url, { headers: { Accept: 'application/json' }, signal: operation.signal });
      if (!playerSession.current(operation)) return;
      if (response.status === 401 || response.status === 403) {
        el.searchStatus.textContent = 'Sign in on the admin page to search.';
        return;
      }
      body = await response.json();
    } catch (err) {
      if (!playerSession.current(operation)) return;
      el.searchStatus.textContent = 'Could not reach the server.';
      return;
    }
    if (!playerSession.current(operation)) return;
    if (!body || !body.ok) {
      el.searchStatus.textContent = (body && body.error) || 'Search failed.';
      return;
    }
    const results = body.results || [];
    if (!results.length) {
      el.searchStatus.textContent = 'Nothing found for that title and language.';
      return;
    }
    el.searchStatus.textContent = results.length + ' found';
    el.searchResults.replaceChildren(buildSearchResults(plan, results));
  }

  function buildSearchResults(plan, results) {
    const fragment = document.createDocumentFragment();
    results.forEach(result => {
      const row = document.createElement('button');
      row.type = 'button';
      row.className = 'search-result';
      row.dataset.fileId = String(result.file_id);
      row.dataset.language = result.language || '';

      const name = document.createElement('span');
      name.className = 'search-result-name';
      name.textContent = result.release || 'Untitled release';
      row.appendChild(name);

      const notes = [];
      if (result.downloads) notes.push(formatCount(result.downloads) + ' downloads');
      if (result.from_trusted) notes.push('trusted uploader');
      if (result.hearing_impaired) notes.push('SDH');
      const hint = document.createElement('span');
      hint.className = 'search-result-hint';
      hint.textContent = notes.join(' \u00b7 ');
      row.appendChild(hint);
      fragment.appendChild(row);
    });
    return fragment;
  }

  function formatCount(value) {
    return value >= 1000 ? Math.round(value / 100) / 10 + 'k' : String(value);
  }

  async function fetchSubtitle(fileId, language) {
    const plan = state.playback;
    if (!plan) return;
    const operation = playerSession.next('subtitle-source');
    el.searchStatus.textContent = 'Downloading\u2026';
    let response;
    try {
      response = await postJSON(API.subtitleFetch, {
        id: plan.id, file_id: Number(fileId), language: language
      }, operation.signal);
    } catch (err) {
      if (!playerSession.current(operation)) return;
      el.searchStatus.textContent = 'Could not reach the server.';
      return;
    }
    let body = null;
    try { body = await response.json(); } catch (err) { /* reported below */ }
    if (!playerSession.current(operation)) return;
    if (!response.ok || !body || !body.ok) {
      el.searchStatus.textContent = (body && body.error) || 'Could not download it.';
      return;
    }
    adoptSubtitleTracks(plan, body.subtitles, body.track);
    closeSubtitleSearch();
    showToast('Subtitle added', 2500);
  }

  async function selectSubtitle(trackId, silent) {
    const plan = state.playback;
    if (!plan) return;

    const track = state.subtitleTracks.find(item => item.id === trackId);

    if ((track && track.burn_in_only) || state.burnSubtitle) {
      // Bitmap subtitles have to be composited by ffmpeg, so restart the stream.
      state.burnSubtitle = track && track.burn_in_only ? trackId : '';
      state.activeSubtitle = trackId;
      showToast('Updating subtitle rendering...', 3000);
      closeSubtitleMenu();
      try {
        const next = await restartStream({ sub: state.burnSubtitle });
        if (!next) return;
        renderSubtitleMenu();
      } catch (err) {
        showToast('Could not enable that track: ' + err.message, 4000);
      }
      return;
    }

    state.activeSubtitle = trackId;
    if (!silent) {
      writeTrackPref({ subtitle: trackId === 'off' ? 'off' : ((track && track.language) || 'on') });
    }
    applyActiveSubtitle();
    renderSubtitleMenu();
    closeSubtitleMenu();
    if (!silent) {
      showToast(trackId === 'off' ? 'Subtitles off'
        : 'Subtitles: ' + (track ? track.label : ''), 1800);
    }
  }
  /* Put a popup directly above the control that opened it.
   *
   * Every menu used to be pinned to the bottom right, so pressing Subtitles
   * on the left opened a panel on the far right, and two menus could land on
   * top of each other.
   */
  function anchorMenu(menu, button) {
    if (!button || button.offsetParent === null) return;
    const host = el.player.getBoundingClientRect();
    const rect = button.getBoundingClientRect();
    const margin = 16;

    menu.style.right = 'auto';
    menu.style.bottom = Math.round(host.bottom - rect.top + 12) + 'px';

    const width = menu.offsetWidth;
    let left = rect.left + rect.width / 2 - width / 2 - host.left;
    left = Math.max(margin, Math.min(left, host.width - width - margin));
    menu.style.left = Math.round(left) + 'px';
  }

  function toggleSubtitleMenu() {
    if (el.subtitleMenu.classList.contains('hidden')) {
      closeMenus();
      renderSubtitleMenu();
      el.subtitleMenu.classList.remove('hidden');
      anchorMenu(el.subtitleMenu, el.btnSubtitles);
      el.btnSubtitles.setAttribute('aria-expanded', 'true');
      const first = $('.popup-item', el.subtitleMenu);
      if (first) first.focus();
      showOSD(true);
    } else {
      closeSubtitleMenu();
    }
  }

  function closeSubtitleMenu() {
    el.subtitleMenu.classList.add('hidden');
    el.btnSubtitles.setAttribute('aria-expanded', 'false');
  }

  // --- Audio tracks ----------------------------------------------------

  // A dual-audio show should keep the language across episodes, so the choice
  // is remembered by language rather than by track number: the dub is not
  // always the same stream in every file. The tracks are only known once the
  // plan arrives, so a mismatch costs one extra request.
  function autoSelectAudio(plan) {
    if (!plan.audio_tracks || plan.audio_tracks.length < 2) return;
    const pref = trackPref();
    const saved = pref && pref.audio;
    if (!saved) return;
    const active = plan.audio_tracks.find(t => t.index === plan.audio);
    if (active && (active.language || '').toLowerCase() === saved.toLowerCase()) return;
    const match = plan.audio_tracks.find(
      t => (t.language || '').toLowerCase() === saved.toLowerCase());
    if (match) selectAudio(match.index, true);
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

    const heading = document.createElement('div');
    heading.className = 'popup-heading';
    heading.textContent = 'Audio';
    menu.appendChild(heading);

    state.audioTracks.forEach(track => {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'popup-item';
      item.setAttribute('role', 'menuitemradio');
      item.setAttribute('aria-checked', String(state.audioTrack === track.index));
      item.dataset.audioIndex = String(track.index);

      const text = document.createElement('span');
      text.className = 'popup-item-label';
      text.textContent = track.label;
      item.appendChild(text);

      const hint = document.createElement('span');
      hint.className = 'popup-item-hint';
      hint.textContent = track.codec + (track.default ? ' \u00b7 Default' : '');
      item.appendChild(hint);
      menu.appendChild(item);
    });

    const pref = trackPref();
    appendPrefNote(menu, pref && pref.audio);
  }

  async function selectAudio(index, silent) {
    const plan = state.playback;
    closeAudioMenu();
    if (!plan || index === state.audioTrack) return;

    const track = state.audioTracks.find(t => t.index === index);
    state.audioTrack = index;
    if (!silent && track && track.language) writeTrackPref({ audio: track.language });

    try {
      const next = await restartStream({ audio: index });
      if (!next) return;
      if (!silent) showToast('Audio: ' + (track ? track.label : 'default'), 2500);
    } catch (err) {
      showToast('Could not switch audio: ' + err.message, 4000);
    }
  }

  function toggleAudioMenu() {
    if (state.audioTracks.length < 2) return;
    if (el.audioMenu.classList.contains('hidden')) {
      closeMenus();
      renderAudioMenu();
      el.audioMenu.classList.remove('hidden');
      anchorMenu(el.audioMenu, el.btnAudio);
      el.btnAudio.setAttribute('aria-expanded', 'true');
      const first = $('.popup-item', el.audioMenu);
      if (first) first.focus();
      showOSD(true);
    } else {
      closeAudioMenu();
    }
  }

  function closeAudioMenu() {
    el.audioMenu.classList.add('hidden');
    el.btnAudio.setAttribute('aria-expanded', 'false');
  }

  function resetAudioPref() {
    forgetTrackPref();
    const fallback = state.audioTracks.find(t => t.default) || state.audioTracks[0];
    showToast('Using the file\u2019s own tracks', 2000);
    if (fallback && fallback.index !== state.audioTrack) selectAudio(fallback.index, true);
    else { renderAudioMenu(); closeAudioMenu(); }
  }

  function resetSubtitlePref() {
    forgetTrackPref();
    showToast('Using the file\u2019s own tracks', 2000);
    selectSubtitle(preferredSubtitle(state.subtitleTracks), true);
  }

  // --- Quality ---------------------------------------------------------
  function updateQualityLabel() {
    const level = state.qualities.find(item => item.id === state.quality);
    el.qualityLabel.textContent = level ? level.label : 'Auto';
  }

  function renderQualityMenu() {
    const menu = el.qualityMenu;
    menu.replaceChildren();

    const heading = document.createElement('div');
    heading.className = 'popup-heading';
    heading.textContent = 'Quality';
    menu.appendChild(heading);

    const plan = state.playback;
    state.qualities.forEach(level => {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'popup-item';
      item.setAttribute('role', 'menuitemradio');
      item.setAttribute('aria-checked', String(state.quality === level.id));
      item.dataset.qualityId = level.id;

      const text = document.createElement('span');
      text.className = 'popup-item-label';
      text.textContent = level.label;
      item.appendChild(text);

      let hint = '';
      if (level.id === 'auto') hint = 'Server default';
      else if (level.id === 'original') {
        hint = plan && plan.height ? plan.height + 'p, no re-encode' : 'No re-encode';
      } else if (plan && plan.height && level.height >= plan.height) {
        hint = 'Re-encode, same size';
      } else {
        hint = 'Re-encode, smaller';
      }
      if (hint) {
        const note = document.createElement('span');
        note.className = 'popup-item-hint';
        note.textContent = hint;
        item.appendChild(note);
      }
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

  async function selectQuality(qualityId) {
    const plan = state.playback;
    if (!plan || qualityId === state.quality) {
      closeQualityMenu();
      return;
    }

    const previousQuality = state.quality;
    state.quality = qualityId;
    try {
      localStorage.setItem('litejelly_quality', qualityId);
    } catch (err) { /* storage unavailable */ }
    closeQualityMenu();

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
    if (el.qualityMenu.classList.contains('hidden')) {
      closeMenus();
      renderQualityMenu();
      el.qualityMenu.classList.remove('hidden');
      anchorMenu(el.qualityMenu, el.btnQuality);
      el.btnQuality.setAttribute('aria-expanded', 'true');
      const first = $('.popup-item', el.qualityMenu);
      if (first) first.focus();
      showOSD(true);
    } else {
      closeQualityMenu();
    }
  }

  function closeQualityMenu() {
    el.qualityMenu.classList.add('hidden');
    el.btnQuality.setAttribute('aria-expanded', 'false');
  }

  function menusOpen() {
    return !el.subtitleMenu.classList.contains('hidden') ||
      !el.audioMenu.classList.contains('hidden') ||
      !el.qualityMenu.classList.contains('hidden') ||
      !el.optionsMenu.classList.contains('hidden') ||
      !el.timingMenu.classList.contains('hidden');
  }

  function closeMenus() {
    closeSubtitleSearch();
    closeSubtitleMenu();
    closeAudioMenu();
    closeQualityMenu();
    closeTimingMenu();
    closeOptionsMenu();
  }

  function toggleOptionsMenu() {
    if (el.optionsMenu.classList.contains('hidden')) {
      closeMenus();
      el.optionsMenu.classList.remove('hidden');
      anchorMenu(el.optionsMenu, el.btnOptions);
      el.btnOptions.setAttribute('aria-expanded', 'true');
      const first = $('.popup-item', el.optionsMenu);
      if (first) first.focus();
      showOSD();
    } else {
      closeOptionsMenu();
      el.btnOptions.focus();
    }
  }

  function closeOptionsMenu() {
    el.optionsMenu.classList.add('hidden');
    el.btnOptions.setAttribute('aria-expanded', 'false');
  }

  // --- Timing ----------------------------------------------------------
  const STEP_SIZES = [1, 10, 50, 250, 1000];
  const TIMING_LIMIT = 60000;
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
  }

  function nudgeTiming(kind, direction) {
    const amount = direction * state.timingStep[kind];
    const value = Math.max(-TIMING_LIMIT,
      Math.min(TIMING_LIMIT, timingValue(kind) + amount));
    setTiming(kind, value);
  }

  function setTiming(kind, value) {
    if (kind === 'audio') {
      state.audioOffset = value;
      store('litejelly_audio_offset', String(value));
      clearTimeout(state.audioApplyTimer);
      state.audioApplyTimer = setTimeout(applyAudioOffset, AUDIO_APPLY_DELAY);
    } else {
      state.subtitleOffset = value;
      store('litejelly_subtitle_offset', String(value));
      // Nothing to refetch: the next poll picks the new cue up.
      state.lastCueKey = null;
      renderSubtitleFrame();
    }
    renderTimingMenu();
  }

  function store(key, value) {
    try {
      localStorage.setItem(key, value);
    } catch (err) { /* storage unavailable */ }
  }

  // --- Dialogue levelling ----------------------------------------------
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
    const active = LEVELS.find(item => item.id === state.audioLevel) || LEVELS[0];
    $('.popup-item-hint span', el.btnLevel).textContent = active.label;
    el.btnLevel.classList.toggle('adjusted', state.audioLevel !== 'off');
  }

  async function cycleLevel() {
    const index = LEVELS.findIndex(item => item.id === state.audioLevel);
    const next = LEVELS[(index + 1) % LEVELS.length];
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

  async function applyAudioOffset() {
    const plan = state.playback;
    const value = state.audioOffset;
    if (!plan || value === state.appliedAudioOffset) return;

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
    if (el.timingMenu.classList.contains('hidden')) {
      // Opened from inside Options, which has to close or the two overlap.
      // That leaves its own button hidden, so anchor to the one still on screen.
      closeMenus();
      renderTimingMenu();
      el.timingMenu.classList.remove('hidden');
      anchorMenu(el.timingMenu, el.btnOptions);
      el.btnTiming.setAttribute('aria-expanded', 'true');
      const first = $('.timing-btn', el.timingMenu);
      if (first) first.focus();
      showOSD(true);
    } else {
      closeTimingMenu();
    }
  }

  function closeTimingMenu() {
    el.timingMenu.classList.add('hidden');
    el.btnTiming.setAttribute('aria-expanded', 'false');
  }

  // --- Progress persistence --------------------------------------------
  function saveProgress(force) {
    const plan = state.playback;
    if (!plan) return;
    const position = displayTime();
    const duration = displayDuration();
    if (!duration || position < 5) return;

    const now = Date.now();
    if (!force && now - state.lastSave < PROGRESS_SAVE_INTERVAL) return;
    if (Math.abs(position - state.lastSavedPosition) < 1) return;
    state.lastSave = now;
    state.lastSavedPosition = position;

    const finished = position >= duration * 0.96;
    const payload = viewerPayload({ id: plan.id, position: position, duration: duration });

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

  // --- OSD -------------------------------------------------------------
  function showOSD(sticky) {
    el.osd.classList.remove('hidden');
    el.player.classList.remove('idle');
    el.subtitleLayer.classList.add('raised');
    clearTimeout(state.osdTimer);
    if (sticky) return;
    state.osdTimer = setTimeout(() => {
      if (!el.video.paused && !menusOpen() && !state.scrubbing) {
        hideOSD();
      }
    }, OSD_TIMEOUT);
  }

  function hideOSD() {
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

  // --- Scrub previews ---------------------------------------------------
  //
  // The server builds one sheet holding every preview frame, so the right
  // cell is shown by moving the background rather than fetching an image per
  // position. Until it exists the bubble is just the time, as before.
  const TRICKPLAY_RETRIES = [4000, 12000, 30000];

  function cancelTrickplay() {
    if (state.trickplayTimer) clearTimeout(state.trickplayTimer);
    state.trickplayTimer = null;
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
    state.trickplayTimer = setTimeout(() => {
      if (playerSession.current(operation)) loadTrickplay(plan, attempt + 1);
    }, TRICKPLAY_RETRIES[attempt]);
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

  // --- Volume, speed, aspect -------------------------------------------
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

  function cycleSpeed() {
    state.speedIndex = (state.speedIndex + 1) % SPEEDS.length;
    const speed = SPEEDS[state.speedIndex];
    el.video.playbackRate = speed;
    $('.popup-item-hint span', el.btnSpeed).textContent = speed + 'x';
    showToast('Speed ' + speed + 'x', 1500);
  }

  function toggleAspect() {
    state.aspect = state.aspect === 'contain' ? 'cover' : 'contain';
    el.video.style.objectFit = state.aspect;
    placeSubtitleLayer();
    $('.popup-item-hint span', el.btnAspect).textContent =
      state.aspect === 'contain' ? 'FIT' : 'FILL';
    showToast(state.aspect === 'contain' ? 'Fit screen' : 'Zoom to fill', 1500);
  }

  function updateTransportLabel() {    $('.popup-item-hint span', el.btnTransport).textContent =
      transportPreference() === 'classic' ? 'Classic' : 'Auto';
  }

  // Rescue switch for a device whose MediaSource misbehaves; Auto is the norm.
  function toggleTransport() {
    const next = transportPreference() === 'classic' ? 'auto' : 'classic';
    try { localStorage.setItem('litejelly_transport', next); } catch (err) { /* private mode */ }
    if (next === 'auto') state.mseFailures = 0;
    updateTransportLabel();
    showToast(next === 'classic' ? 'Classic streaming' : 'Buffered streaming when possible', 2000);
    const plan = state.playback;
    if (plan && !plan.native_seek) startPlayback(plan, displayTime());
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

    if (viewerPickerOpen()) {
      handleViewerPickerKeys(event);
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
    if (isTypingTarget(event.target) && event.target !== el.seekRange) return;

    // 10009 (Tizen) and 461 (webOS) are the remote's Back button.
    const isBackKey = event.keyCode === 10009 || event.keyCode === 461;

    if (menusOpen() &&
        (event.key === 'Escape' || event.key === 'Backspace' || isBackKey)) {
      event.preventDefault();
      const wasQuality = !el.qualityMenu.classList.contains('hidden');
      closeMenus();
      (wasQuality ? el.btnQuality : el.btnSubtitles).focus();
      return;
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
      case 'm': applyVolume(el.video.muted || el.video.volume === 0 ? 1 : 0); break;
      case 'c': toggleSubtitleMenu(); break;
      case 'b': toggleAudioMenu(); break;
      case 'q': toggleQualityMenu(); break;
      case 'a': toggleTimingMenu(); break;
      case 'n': playSibling('next_id'); break;
      case 'p': playSibling('prev_id'); break;
      case 's': skipCurrentSegment(); break;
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

  // --- Wiring ----------------------------------------------------------
  function cacheElements() {
    el.serverName = $('#server-name');
    el.searchInput = $('#search-input');
    el.mediaCount = $('#media-count');
    el.viewerBtn = $('#viewer-btn');
    el.viewerPicker = $('#viewer-picker');
    el.viewerList = $('#viewer-list');
    el.library = $('#library');
    el.libraryHeader = $('.library-header');
    el.mainNav = $('#main-nav');
    el.sectionTitle = $('#section-title');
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
    el.episodeSection = $('#episode-list-section');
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
    el.heroEyebrow = $('#hero-eyebrow');
    el.heroTitle = $('#hero-title');
    el.heroMeta = $('#hero-meta');
    el.heroPlot = $('#hero-plot');
    el.heroPlay = $('#hero-play');
    el.heroBrowse = $('#hero-browse');
    el.sortSelect = $('#sort-select');
    el.player = $('#player');
    el.video = $('#video-player');
    el.subtitleLayer = $('#subtitle-layer');
    el.buffering = $('#buffering');
    el.osd = $('#osd');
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
    el.btnSpeed = $('#btn-speed');
    el.btnAspect = $('#btn-aspect');
    el.btnTransport = $('#btn-transport');
    el.btnLevel = $('#btn-level');
    el.btnPrevEpisode = $('#btn-prev-episode');
    el.btnNextEpisode = $('#btn-next-episode');
    el.skipSegment = $('#skip-segment');
    el.upNext = $('#up-next');
    el.upNextTitle = $('#up-next-heading');
    el.upNextSub = $('#up-next-sub');
    el.upNextPlay = $('#up-next-play');
    el.upNextCancel = $('#up-next-cancel');
    el.upNextCountdown = $('#up-next-countdown');
    el.upNextStill = $('#up-next-still');
    el.toast = $('#toast');
    cardTemplate = $('#card-template');
  }

  function bindChipGroup(group, key) {
    if (!group) return;
    $$('.chip', group).forEach(chip => {
      chip.addEventListener('click', () => {
        $$('.chip', group).forEach(other => {
          other.classList.remove('active');
          other.setAttribute('aria-pressed', 'false');
        });
        chip.classList.add('active');
        chip.setAttribute('aria-pressed', 'true');
        state[key] = chip.dataset[key];
        if (key === 'category' && state.seriesId) closeSeries();
        applyFilters();
      });
    });
  }

  function bindLibraryEvents() {
    const onCardActivate = event => {
      const card = event.target.closest('.card');
      if (!card) return;
      if (card.dataset.seriesId) openSeries(card.dataset.seriesId);
      else if (card.dataset.id) openVideo(card.dataset.id);
    };
    el.grid.addEventListener('click', onCardActivate);
    el.continueRow.addEventListener('click', onCardActivate);
    el.rails.addEventListener('click', onCardActivate);

    el.seriesBack.addEventListener('click', () => {
      closeSeries();
      focusFirstCard();
    });

    el.searchInput.addEventListener('input', debounce(event => {
      state.query = event.target.value.trim();
      // A search spans the whole library, not the series being browsed.
      if (state.query && state.seriesId) closeSeries();
      applyFilters();
    }, 180));

    el.sortSelect.addEventListener('change', event => {
      state.sort = event.target.value;
      applyFilters();
    });

    bindChipGroup(el.watchChips, 'watch');
    el.genreSelect.addEventListener('change', event => {
      state.genre = event.target.value;
      applyFilters();
    });
    $$('.nav-link', el.mainNav).forEach(link => {
      link.addEventListener('click', () => selectCategory(link.dataset.category));
    });

    $('#rescan-btn').addEventListener('click', async () => {
      showToast('Rescanning library...');
      try {
        await postJSON(API.rescan, {});
        setTimeout(() => loadLibrary({ silent: true }), 1500);
      } catch (err) {
        showToast('Rescan failed', 3000);
      }
    });

    $('#fullscreen-btn').addEventListener('click', toggleFullscreen);
    el.viewerBtn.addEventListener('click', openViewerPicker);
  }

  function bindPlayerEvents() {
    const video = el.video;

    $('#player-back-btn').addEventListener('click', () => exitPlayer());
    el.btnPrevEpisode.addEventListener('click', () => playSibling('prev_id'));
    el.btnNextEpisode.addEventListener('click', () => playSibling('next_id'));
    el.skipSegment.addEventListener('click', skipCurrentSegment);
    el.upNextCancel.addEventListener('click', dismissUpNext);
    el.upNextPlay.addEventListener('click', () => playUpNext());
    $('#player-fs-btn').addEventListener('click', toggleFullscreen);
    $('#btn-play-pause').addEventListener('click', togglePlayPause);
    $('#btn-rewind').addEventListener('click', () => seekBy(-SEEK_SMALL));
    $('#btn-forward').addEventListener('click', () => seekBy(SEEK_SMALL));
    el.btnAspect.addEventListener('click', toggleAspect);
    el.btnTransport.addEventListener('click', toggleTransport);
    el.btnLevel.addEventListener('click', cycleLevel);
    el.btnSpeed.addEventListener('click', cycleSpeed);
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

    $('#search-close').addEventListener('click', closeSubtitleSearch);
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

    el.btnQuality.addEventListener('click', event => {
      event.stopPropagation();
      toggleQualityMenu();
    });
    el.qualityMenu.addEventListener('click', event => {
      const item = event.target.closest('.popup-item');
      if (item) selectQuality(item.dataset.qualityId);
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
      if (menusOpen()) {
        closeMenus();
        return;
      }
      if (el.osd.classList.contains('hidden')) {
        showOSD();
      } else {
        togglePlayPause();
        showOSD();
      }
    });

    // The hidden OSD has pointer-events disabled, so listen on the container.
    el.player.addEventListener('mousemove', () => {
      const now = Date.now();
      if (now - state.lastPointerMove < 120) return;
      state.lastPointerMove = now;
      showOSD();
    });
    el.player.addEventListener('mouseleave', () => {
      if (!el.video.paused && !menusOpen()) hideOSD();
    });
    el.player.addEventListener('dblclick', event => {
      if (event.target.closest('.osd-bottom, .osd-top, .popup-menu')) return;
      toggleFullscreen();
    });

    el.seekRange.addEventListener('pointerdown', () => {
      state.scrubbing = true;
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
      placeSubtitleLayer();
    });
    video.addEventListener('progress', updateOSD);
    video.addEventListener('durationchange', updateOSD);
    video.addEventListener('waiting', () => {
      el.buffering.classList.remove('hidden');
      watchStall();
    });
    video.addEventListener('seeking', () => el.buffering.classList.remove('hidden'));
    video.addEventListener('canplay', () => el.buffering.classList.add('hidden'));
    video.addEventListener('playing', () => el.buffering.classList.add('hidden'));

    video.addEventListener('play', () => {
      $('#icon-play').classList.add('hidden');
      $('#icon-pause').classList.remove('hidden');
      acquireWakeLock();
    });

    video.addEventListener('pause', () => {
      $('#icon-play').classList.remove('hidden');
      $('#icon-pause').classList.add('hidden');
      // The centred transport already shows the state, so keep it on screen.
      if (state.playback) showOSD(true);
      saveProgress(true);
      releaseWakeLock();
    });

    video.addEventListener('ended', () => {
      if (!state.playback) return;
      const duration = displayDuration();
      // A restarted ffmpeg pipe can end early; only treat a real end as finished.
      if (!state.playback.native_seek && duration && displayTime() < duration - 5) {
        el.buffering.classList.add('hidden');
        // The classic pipe has no other way to notice that the server closed it.
        const idle = state.restartAt === null && state.pendingSeek === null &&
          !playerSession.planning();
        if (state.transport === 'classic' && idle) {
          if (streamMayReconnect()) {
            el.buffering.classList.remove('hidden');
            classicLoad(displayTime(), false, playerSession.next('source'));
          } else {
            showToast('The server keeps closing the stream', 5000);
          }
        }
        return;
      }
      const id = state.playback.id;
      const nextId = state.playback.next_id;
      postJSON(API.progress, viewerPayload({ id: id, position: 0, duration: duration,
                                            finished: true }))
        .catch(() => {});
      state.progress[id] = {
        video_id: id, position: 0, duration: duration,
        finished: true, updated_at: Date.now() / 1000
      };

      const following = nextId && state.videos.find(item => item.id === nextId);
      // The card has normally been on screen through the credits already, so
      // reaching the end is the cue to go, not to start a countdown.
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
      if (state.transport === 'mse') {
        mseFallback('media error ' + video.error.code, displayTime());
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
      showToast(messages[video.error.code] || 'Playback error', 5000);
    });

    document.addEventListener('click', event => {
      if (!menusOpen()) return;
      const insideMenu = event.target.closest('.popup-menu');
      const onToggle = el.btnSubtitles.contains(event.target) ||
        el.btnAudio.contains(event.target) ||
        el.btnQuality.contains(event.target);
      if (!insideMenu && !onToggle) closeMenus();
    });
  }

  // Flexbox gap landed well after grid gap; older TV browsers need margins.
  function detectFlexGap() {
    const probe = document.createElement('div');
    probe.style.cssText =
      'display:flex;flex-direction:column;row-gap:12px;position:absolute;visibility:hidden';
    probe.appendChild(document.createElement('div'));
    probe.appendChild(document.createElement('div'));
    document.body.appendChild(probe);
    const supported = probe.scrollHeight === 12;
    probe.parentNode.removeChild(probe);
    if (!supported) document.documentElement.classList.add('no-flex-gap');
  }

  function init() {
    applyProfile(storedProfile() || detectProfile(), false);
    watchInputModality();
    cacheElements();
    detectFlexGap();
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
      const savedOffset = parseInt(localStorage.getItem('litejelly_audio_offset'), 10);
      if (!isNaN(savedOffset)) state.audioOffset = savedOffset;
      state.appliedAudioOffset = state.audioOffset;
      const savedSubs = parseInt(localStorage.getItem('litejelly_subtitle_offset'), 10);
      if (!isNaN(savedSubs)) state.subtitleOffset = savedSubs;
      const savedLevel = localStorage.getItem('litejelly_audio_level');
      if (savedLevel) state.audioLevel = savedLevel;
    } catch (err) { /* storage unavailable */ }
    applyVolume(storedVolume);
    updateQualityLabel();
    updateSyncLabel();
    updateTransportLabel();
    updateLevelLabel();

    document.addEventListener('keydown', handleKeyDown);
    document.addEventListener('fullscreenchange', () => { syncFullscreenIcons(); placeSubtitleLayer(); });
    document.addEventListener('webkitfullscreenchange', () => { syncFullscreenIcons(); placeSubtitleLayer(); });
    // Not passive: the wheel has to be taken over while the rail can move.
    document.addEventListener('wheel', onRailWheel, { passive: false });

    window.addEventListener('popstate', () => {
      if (state.view === 'PLAYER') exitPlayer(true);
    });

    window.addEventListener('resize', debounce(() => {
      if (state.view === 'LIBRARY') measureColumns();
      else placeSubtitleLayer();
    }, 200));

    window.addEventListener('pagehide', () => saveProgress(true));
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) saveProgress(true);
      else if (state.view === 'PLAYER' && !el.video.paused) acquireWakeLock();
    });

    loadConfig();
    startViewer();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
