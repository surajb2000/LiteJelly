/* LiteJelly Music library & persistent mini-player (no build step, DOM APIs only). */
(function () {
  'use strict';

  var state = {
    tracks: [],
    albums: [],
    artists: [],
    playlists: [],
    query: '',
    tab: 'tracks',
    npTab: 'queue',
    activeAlbumId: '',
    activeArtistName: '',
    activePlaylistId: null,
    pickerTrackId: '',
    lyrics: { found: false, synced: false, lines: [], trackId: '', activeIdx: -1 },
    queue: [],
    queueIndex: -1,
    seekOffset: 0,
    wantPlay: false,
    stateLoaded: false,
    shuffle: false,
    repeat: 'off', // off | all | one
    muted: false,
    volume: 1,
    hasMusicDirs: false
  };
  var stateSaveTimer = null;
  var toastTimer = null;

  function $(id) { return document.getElementById(id); }

  function clear(node) {
    while (node && node.firstChild) { node.removeChild(node.firstChild); }
  }

  function formatTime(sec) {
    var num = Number(sec);
    if (!isFinite(num) || num < 0) { return '0:00'; }
    var total = Math.max(0, Math.floor(num));
    var h = Math.floor(total / 3600);
    var m = Math.floor((total % 3600) / 60);
    var s = total % 60;
    if (h > 0) {
      return h + ':' + (m < 10 ? '0' : '') + m + ':' + (s < 10 ? '0' : '') + s;
    }
    return m + ':' + (s < 10 ? '0' : '') + s;
  }

  function showToast(msg) {
    var node = $('music-toast');
    if (!node) { return; }
    node.textContent = msg;
    node.hidden = false;
    if (toastTimer) { clearTimeout(toastTimer); }
    toastTimer = setTimeout(function () { node.hidden = true; }, 2400);
  }

  function coverUrl(trackId, size) {
    return '/api/music/cover?id=' + encodeURIComponent(trackId) + '&w=' + (size || 320);
  }

  function streamUrl(trackId, transcode, startSec) {
    var base = '/media/music?id=' + encodeURIComponent(trackId);
    if (transcode) {
      base += '&transcode=' + encodeURIComponent(transcode);
      if (startSec && startSec > 0 && isFinite(startSec)) {
        base += '&ss=' + encodeURIComponent(startSec.toFixed(2));
      }
    }
    return base;
  }

  var CROSSFADE_KEY = 'litejelly_music_crossfade';
  var RG_KEY = 'litejelly_music_replaygain';
  var audioSlot = 0; // 0 => #music-audio, 1 => #music-audio-b
  var preloadedIndex = -1;
  var preloadedTrackId = '';
  var crossfading = false;
  var crossfadeRaf = 0;
  var crossfadeFromEl = null;
  var crossfadeToEl = null;
  var crossfadeToIndex = -1;

  function activeAudio() {
    return $(audioSlot === 0 ? 'music-audio' : 'music-audio-b');
  }

  function standbyAudio() {
    return $(audioSlot === 0 ? 'music-audio-b' : 'music-audio');
  }

  function getCrossfadeSec() {
    try {
      var v = parseInt(localStorage.getItem(CROSSFADE_KEY) || '0', 10);
      return (v === 2 || v === 4 || v === 6 || v === 8) ? v : 0;
    } catch (e) { return 0; }
  }

  function getRgMode() {
    try {
      var m = localStorage.getItem(RG_KEY) || 'track';
      return (m === 'off' || m === 'track' || m === 'album') ? m : 'track';
    } catch (e) { return 'track'; }
  }

  function rgMultiplier(track) {
    var mode = getRgMode();
    if (!track || mode === 'off') { return 1; }
    var gainDb = mode === 'album'
      ? (typeof track.rg_album_gain === 'number' ? track.rg_album_gain : track.rg_track_gain)
      : track.rg_track_gain;
    if (typeof gainDb !== 'number' || !isFinite(gainDb)) { return 1; }
    var lin = Math.pow(10, gainDb / 20);
    if (typeof track.rg_track_peak === 'number' && track.rg_track_peak > 0 && lin * track.rg_track_peak > 1) {
      lin = 1 / track.rg_track_peak;
    }
    return Math.max(0.1, Math.min(1, lin));
  }

  function targetVolumeFor(track) {
    return Math.max(0, Math.min(1, state.volume * rgMultiplier(track)));
  }

  function cancelCrossfade() {
    if (crossfadeRaf) {
      cancelAnimationFrame(crossfadeRaf);
      crossfadeRaf = 0;
    }
    if (crossfading) {
      if (crossfadeFromEl) {
        try { crossfadeFromEl.pause(); crossfadeFromEl.currentTime = 0; } catch (e) {}
      }
      if (crossfadeToEl) {
        try { crossfadeToEl.pause(); crossfadeToEl.currentTime = 0; } catch (e) {}
      }
      crossfadeFromEl = null;
      crossfadeToEl = null;
      crossfadeToIndex = -1;
      crossfading = false;
    }
    var a = activeAudio();
    if (a) { a.volume = targetVolumeFor(state.queue[state.queueIndex]); }
  }

  function nextQueueIndex(fromEnd) {
    if (!state.queue.length) { return -1; }
    if (fromEnd && state.repeat === 'one') { return state.queueIndex; }
    if (state.queueIndex + 1 < state.queue.length) { return state.queueIndex + 1; }
    if (state.repeat === 'all' || !fromEnd) { return 0; }
    return -1;
  }

  function preloadNextTrack() {
    var nxtIdx = nextQueueIndex(true);
    if (nxtIdx < 0 || nxtIdx === state.queueIndex) {
      preloadedIndex = -1;
      preloadedTrackId = '';
      return;
    }
    var nxt = state.queue[nxtIdx];
    if (!nxt) { return; }
    if (preloadedIndex === nxtIdx && preloadedTrackId === nxt.id) { return; }
    var sb = standbyAudio();
    if (!sb) { return; }
    preloadedIndex = nxtIdx;
    preloadedTrackId = nxt.id;
    sb.dataset.transcoded = nxt.needs_transcode ? '1' : '';
    sb.src = streamUrl(nxt.id, nxt.needs_transcode ? preferredTranscode(nxt) : '');
    sb.volume = 0;
    sb.muted = state.muted;
    try { sb.load(); } catch (e) {}
  }

  function beginCrossfade(nxtIdx, fadeSec) {
    var nxt = state.queue[nxtIdx];
    var outEl = activeAudio();
    var inEl = standbyAudio();
    if (!nxt || !outEl || !inEl || crossfading) { return; }
    if (preloadedIndex !== nxtIdx || preloadedTrackId !== nxt.id) {
      preloadNextTrack();
    }
    crossfading = true;
    crossfadeFromEl = outEl;
    crossfadeToEl = inEl;
    crossfadeToIndex = nxtIdx;

    var outBase = outEl.volume;
    var inTarget = targetVolumeFor(nxt);
    inEl.muted = state.muted;
    inEl.volume = 0;
    inEl.play().catch(function () {
      cancelCrossfade();
    });

    var startAt = performance.now();
    var durationMs = Math.max(500, fadeSec * 1000);
    function step(now) {
      if (!crossfading) { return; }
      var t = Math.max(0, Math.min(1, (now - startAt) / durationMs));
      // Equal-power curve keeps perceived loudness steady through the overlap.
      outEl.volume = Math.max(0, Math.min(1, outBase * Math.cos(t * Math.PI * 0.5)));
      inEl.volume = Math.max(0, Math.min(1, inTarget * Math.sin(t * Math.PI * 0.5)));
      if (t < 1) {
        crossfadeRaf = requestAnimationFrame(step);
        return;
      }
      crossfadeRaf = 0;
      try { outEl.pause(); outEl.currentTime = 0; } catch (e) {}
      audioSlot = audioSlot === 0 ? 1 : 0;
      state.queueIndex = nxtIdx;
      state.seekOffset = 0;
      preloadedIndex = -1;
      preloadedTrackId = '';
      crossfadeFromEl = null;
      crossfadeToEl = null;
      crossfadeToIndex = -1;
      crossfading = false;
      inEl.volume = targetVolumeFor(nxt);
      syncNowPlayingMeta(nxt);
      updateMediaSession(nxt);
      loadLyrics(nxt.id);
      renderQueue();
      renderCurrent();
      scheduleSaveState();
      syncTimeUi();
    }
    crossfadeRaf = requestAnimationFrame(step);
  }

  function effectiveDuration() {
    var audio = activeAudio();
    if (audio && isFinite(audio.duration) && audio.duration > 0) {
      return audio.duration;
    }
    var cur = state.queue[state.queueIndex];
    if (cur && isFinite(cur.duration) && cur.duration > 0) {
      return Number(cur.duration);
    }
    return 0;
  }

  function effectiveCurrentTime() {
    var audio = activeAudio();
    var base = (audio && isFinite(audio.currentTime) && audio.currentTime > 0) ? audio.currentTime : 0;
    return (audio && audio.dataset.transcoded ? state.seekOffset : 0) + base;
  }

  function seekTo(seconds) {
    cancelCrossfade();
    var audio = activeAudio();
    var cur = state.queue[state.queueIndex];
    if (!audio || !cur) { return; }
    var dur = effectiveDuration();
    var target = Math.max(0, dur > 0 ? Math.min(dur, Number(seconds) || 0) : Math.max(0, Number(seconds) || 0));
    if (audio.dataset.transcoded) {
      state.seekOffset = target;
      var wasPaused = audio.paused;
      audio.src = streamUrl(cur.id, preferredTranscode(cur), target);
      if (!wasPaused) { audio.play().catch(function () {}); }
    } else if (isFinite(audio.duration) && audio.duration > 0) {
      audio.currentTime = target;
    }
    syncTimeUi();
  }

  function syncTimeUi() {
    var curTime = effectiveCurrentTime();
    var dur = effectiveDuration();
    var elapsedTxt = formatTime(curTime);
    var durTxt = dur > 0 ? formatTime(dur) : '0:00';
    var pct = dur > 0 ? String(Math.max(0, Math.min(100, (curTime / dur) * 100))) : '0';
    $('mp-elapsed').textContent = elapsedTxt;
    $('mp-duration').textContent = durTxt;
    $('mp-seek').value = pct;
    if ($('np-elapsed')) { $('np-elapsed').textContent = elapsedTxt; }
    if ($('np-duration')) { $('np-duration').textContent = durTxt; }
    if ($('np-seek')) { $('np-seek').value = pct; }
    highlightActiveLyric(curTime);
    if (state.wantPlay && dur > 8 && curTime >= 3 && !crossfading) {
      preloadNextTrack();
      var cf = getCrossfadeSec();
      var rem = dur - curTime;
      if (cf > 0 && rem > 0.2 && rem <= cf && state.repeat !== 'one') {
        var nxtIdx = nextQueueIndex(true);
        if (nxtIdx >= 0 && nxtIdx !== state.queueIndex) {
          beginCrossfade(nxtIdx, Math.min(cf, rem));
        }
      }
    }
  }

  function preferredTranscode(track) {
    return track && track.lossless ? 'flac' : 'mp3';
  }

  function renderArt(container, trackId, fallbackText, isRound) {
    clear(container);
    container.classList.toggle('is-round', !!isRound);
    if (trackId) {
      var img = document.createElement('img');
      img.src = coverUrl(trackId, 360);
      img.alt = '';
      img.loading = 'lazy';
      img.onerror = function () {
        clear(container);
        container.appendChild(document.createTextNode((fallbackText || '?').charAt(0).toUpperCase()));
      };
      container.appendChild(img);
    } else {
      container.appendChild(document.createTextNode((fallbackText || '?').charAt(0).toUpperCase()));
    }
  }

  function matchesQuery(text) {
    if (!state.query) { return true; }
    return String(text || '').toLowerCase().indexOf(state.query) !== -1;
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
    var segs = document.querySelectorAll('.music-seg');
    for (var i = 0; i < segs.length; i++) { glide(segs[i], instant); }
  }

  function setNowPlayingTab(tab) {
    state.npTab = tab === 'lyrics' ? 'lyrics' : 'queue';
    var qActive = state.npTab === 'queue';
    if ($('np-tab-queue')) {
      $('np-tab-queue').classList.toggle('active', qActive);
      $('np-tab-queue').setAttribute('aria-selected', qActive ? 'true' : 'false');
    }
    if ($('np-tab-lyrics')) {
      $('np-tab-lyrics').classList.toggle('active', !qActive);
      $('np-tab-lyrics').setAttribute('aria-selected', !qActive ? 'true' : 'false');
    }
    if ($('np-queue-panel')) { $('np-queue-panel').hidden = !qActive; }
    if ($('np-lyrics-panel')) { $('np-lyrics-panel').hidden = qActive; }
    syncGliders(false);
    if (!qActive) { renderLyrics(); }
  }

  function openNowPlaying() {
    if (!state.queue.length || state.queueIndex < 0) { return; }
    $('queue-drawer').hidden = true;
    $('lyrics-drawer').hidden = true;
    $('mp-queue-btn').setAttribute('aria-expanded', 'false');
    $('mp-lyrics-btn').setAttribute('aria-expanded', 'false');
    $('np-overlay').hidden = false;
    document.body.style.overflow = 'hidden';
    syncGliders(true);
    syncTimeUi();
  }

  function closeNowPlaying() {
    if ($('np-overlay').hidden) { return; }
    $('np-overlay').hidden = true;
    document.body.style.overflow = '';
  }

  function playNext(track) {
    if (!track) { return; }
    if (!state.queue.length || state.queueIndex < 0) {
      state.queue = [track];
      playAt(0);
      return;
    }
    state.queue.splice(state.queueIndex + 1, 0, track);
    renderQueue();
    showToast('Playing next: ' + track.title);
  }

  function removeFromQueue(idx) {
    if (idx < 0 || idx >= state.queue.length || idx === state.queueIndex) { return; }
    state.queue.splice(idx, 1);
    if (idx < state.queueIndex) { state.queueIndex -= 1; }
    renderQueue();
  }

  function appendToQueue(tracks, label) {
    if (!tracks || !tracks.length) { return; }
    if (!state.queue.length || state.queueIndex < 0) {
      startQueue(tracks, 0, false);
      return;
    }
    state.queue = state.queue.concat(tracks);
    renderQueue();
    showToast('Added ' + tracks.length + (tracks.length === 1 ? ' track' : ' tracks') + (label ? ' from ' + label : '') + ' to queue');
  }

  function clearQueue() {
    if (!state.queue.length) { return; }
    var cur = state.queue[state.queueIndex];
    if (cur) {
      state.queue = [cur];
      state.queueIndex = 0;
    } else {
      state.queue = [];
      state.queueIndex = -1;
    }
    renderQueue();
    showToast('Queue cleared');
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
    html.classList.add('lj-theme-switching');
    if (theme) { html.setAttribute('data-theme', theme); }
    if (seed) { html.setAttribute('data-seed', seed); }
    if (accent && /^#[0-9a-fA-F]{6}$/.test(accent)) {
      html.style.setProperty('--accent', accent);
    }
    void html.offsetWidth;
    requestAnimationFrame(function () { html.classList.remove('lj-theme-switching'); });
  }

  function setTab(tab) {
    state.tab = tab;
    state.activeAlbumId = '';
    state.activeArtistName = '';
    state.activePlaylistId = null;
    $('panel-album-detail').hidden = true;
    $('panel-playlist-detail').hidden = true;
    ['albums', 'artists', 'tracks', 'playlists'].forEach(function (name) {
      var active = name === tab;
      var btn = $('tab-' + name);
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      $('panel-' + name).hidden = !active;
    });
    syncGliders(false);
    renderCurrent();
  }

  function findTrackById(trackId) {
    for (var i = 0; i < state.tracks.length; i++) {
      if (state.tracks[i].id === trackId) { return state.tracks[i]; }
    }
    return null;
  }

  function apiPost(url, body) {
    return fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'Origin': window.location.origin },
      body: JSON.stringify(body || {})
    }).then(function (r) { return r.json().then(function (d) { return { ok: r.ok, data: d }; }); });
  }

  function scheduleSaveState() {
    if (stateSaveTimer) { clearTimeout(stateSaveTimer); }
    stateSaveTimer = setTimeout(function () {
      stateSaveTimer = null;
      var audio = activeAudio();
      var cur = state.queue[state.queueIndex];
      apiPost('/api/music/state', {
        last_track_id: cur ? cur.id : '',
        position: audio ? (audio.currentTime || 0) : 0,
        volume: state.volume,
        shuffle: state.shuffle,
        repeat_mode: state.repeat
      }).catch(function () {});
    }, 600);
  }

  function buildTrackRow(track, idx, listForQueue, opts) {
    var wrap = document.createElement('div');
    wrap.className = 'track-row-wrap';
    wrap.setAttribute('role', 'listitem');
    var current = state.queue[state.queueIndex];
    var row = document.createElement('button');
    row.type = 'button';
    row.className = 'track-row' + (current && current.id === track.id ? ' is-playing' : '');

    var num = document.createElement('span');
    num.className = 'track-num';
    num.appendChild(document.createTextNode(track.track_no > 0 ? String(track.track_no) : String(idx + 1)));

    var info = document.createElement('span');
    info.className = 'track-info';
    var name = document.createElement('span');
    name.className = 'track-name';
    name.appendChild(document.createTextNode(track.title));
    var meta = document.createElement('span');
    meta.className = 'track-meta';
    meta.appendChild(document.createTextNode(track.artist + ' \u00b7 ' + track.album));
    info.appendChild(name);
    info.appendChild(meta);

    var dur = document.createElement('span');
    dur.className = 'track-dur';
    if (track.quality_badge) {
      var pill = document.createElement('span');
      pill.className = 'quality-pill' + (track.hi_res ? ' is-hires' : '');
      pill.appendChild(document.createTextNode(track.hi_res ? ('HI-RES \u00b7 ' + track.quality_badge) : track.quality_badge));
      meta.appendChild(document.createTextNode(' '));
      meta.appendChild(pill);
    }
    if (track.needs_transcode) {
      var tc = document.createElement('span');
      tc.className = 'quality-pill is-transcode';
      tc.appendChild(document.createTextNode('Transcode'));
      meta.appendChild(document.createTextNode(' '));
      meta.appendChild(tc);
    }
    dur.appendChild(document.createTextNode(track.duration > 0 ? formatTime(track.duration) : '—'));

    row.appendChild(num);
    row.appendChild(info);
    row.appendChild(dur);
    row.addEventListener('click', function () {
      startQueue(listForQueue, idx, false);
    });
    wrap.appendChild(row);

    var act = document.createElement('button');
    act.type = 'button';
    act.className = 'icon-btn track-act';
    if (opts && opts.playlistId) {
      act.setAttribute('aria-label', 'Remove from playlist');
      act.title = 'Remove from playlist';
      act.appendChild(document.createTextNode('\u00d7'));
      act.addEventListener('click', function () {
        removeTrackFromPlaylist(opts.playlistId, track.id);
      });
    } else {
      var nextBtn = document.createElement('button');
      nextBtn.type = 'button';
      nextBtn.className = 'icon-btn track-act track-next-btn';
      nextBtn.setAttribute('aria-label', 'Play next');
      nextBtn.title = 'Play next';
      var nsvg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      nsvg.setAttribute('viewBox', '0 0 24 24');
      nsvg.setAttribute('width', '16');
      nsvg.setAttribute('height', '16');
      nsvg.setAttribute('fill', 'none');
      nsvg.setAttribute('stroke', 'currentColor');
      nsvg.setAttribute('stroke-width', '2');
      nsvg.setAttribute('stroke-linecap', 'round');
      nsvg.setAttribute('stroke-linejoin', 'round');
      nsvg.setAttribute('aria-hidden', 'true');
      var path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('d', 'M4 6h10M4 12h10M4 18h6');
      var tri = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      tri.setAttribute('d', 'M16 12l5 3-5 3z');
      nsvg.appendChild(path);
      nsvg.appendChild(tri);
      nextBtn.appendChild(nsvg);
      nextBtn.addEventListener('click', function () { playNext(track); });
      wrap.appendChild(nextBtn);

      act.setAttribute('aria-label', 'Add to playlist');
      act.title = 'Add to playlist';
      act.appendChild(document.createTextNode('+'));
      act.addEventListener('click', function () { openPlaylistPicker(track.id); });
    }
    wrap.appendChild(act);
    return wrap;
  }

  function renderAlbums() {
    var banner = $('artist-banner');
    if (banner) {
      banner.hidden = !state.activeArtistName;
      if (state.activeArtistName && $('artist-banner-name')) {
        $('artist-banner-name').textContent = state.activeArtistName;
      }
    }
    var grid = $('albums-grid');
    clear(grid);
    var items = state.albums.filter(function (alb) {
      if (state.activeArtistName && alb.artist.toLowerCase() !== state.activeArtistName.toLowerCase()) {
        return false;
      }
      return matchesQuery(alb.title) || matchesQuery(alb.artist);
    });
    items.forEach(function (alb) {
      var card = document.createElement('button');
      card.type = 'button';
      card.className = 'music-card';
      card.setAttribute('role', 'listitem');
      var art = document.createElement('div');
      art.className = 'card-art';
      renderArt(art, alb.cover_track_id, alb.title, false);
      var title = document.createElement('div');
      title.className = 'card-title';
      title.appendChild(document.createTextNode(alb.title));
      var sub = document.createElement('div');
      sub.className = 'card-sub';
      sub.appendChild(document.createTextNode(alb.artist + (alb.year ? ' \u00b7 ' + alb.year : '')));
      card.appendChild(art);
      card.appendChild(title);
      card.appendChild(sub);
      card.addEventListener('click', function () { openAlbum(alb.id); });
      grid.appendChild(card);
    });
  }

  function renderArtists() {
    var grid = $('artists-grid');
    clear(grid);
    var items = state.artists.filter(function (art) { return matchesQuery(art.name); });
    items.forEach(function (artist) {
      var card = document.createElement('button');
      card.type = 'button';
      card.className = 'music-card';
      card.setAttribute('role', 'listitem');
      var art = document.createElement('div');
      art.className = 'card-art is-round';
      renderArt(art, artist.cover_track_id, artist.name, true);
      var title = document.createElement('div');
      title.className = 'card-title';
      title.appendChild(document.createTextNode(artist.name));
      var sub = document.createElement('div');
      sub.className = 'card-sub';
      sub.appendChild(document.createTextNode(
        artist.album_count + (artist.album_count === 1 ? ' album' : ' albums') +
        ' \u00b7 ' + artist.track_count + (artist.track_count === 1 ? ' track' : ' tracks')
      ));
      card.appendChild(art);
      card.appendChild(title);
      card.appendChild(sub);
      card.addEventListener('click', function () {
        setTab('albums');
        state.activeArtistName = artist.name;
        renderAlbums();
      });
      grid.appendChild(card);
    });
  }

  function renderTracks() {
    var list = $('tracks-list');
    clear(list);
    var items = state.tracks.filter(function (t) {
      return matchesQuery(t.title) || matchesQuery(t.artist) || matchesQuery(t.album);
    }).slice().sort(function (a, b) {
      return String(a.title || '').localeCompare(String(b.title || ''), undefined, { sensitivity: 'base' });
    });
    items.forEach(function (t, i) { list.appendChild(buildTrackRow(t, i, items)); });
  }

  function openAlbum(albumId) {
    var album = null;
    for (var i = 0; i < state.albums.length; i++) {
      if (state.albums[i].id === albumId) { album = state.albums[i]; break; }
    }
    if (!album) { return; }
    state.activeAlbumId = albumId;
    var tracks = state.tracks.filter(function (t) { return t.album_id === albumId; });
    renderArt($('detail-cover'), album.cover_track_id, album.title, false);
    $('detail-title').textContent = album.title;
    $('detail-sub').textContent = album.artist + (album.year ? ' \u00b7 ' + album.year : '') +
      ' \u00b7 ' + tracks.length + (tracks.length === 1 ? ' track' : ' tracks');
    var list = $('detail-tracks');
    clear(list);
    tracks.forEach(function (t, idx) { list.appendChild(buildTrackRow(t, idx, tracks)); });
    $('album-play-all').onclick = function () { startQueue(tracks, 0, false); };
    $('album-shuffle').onclick = function () { startQueue(tracks, 0, true); };
    if ($('album-queue-add')) { $('album-queue-add').onclick = function () { appendToQueue(tracks, album.title); }; }
    $('panel-albums').hidden = true;
    $('panel-artists').hidden = true;
    $('panel-tracks').hidden = true;
    var panel = $('panel-album-detail');
    panel.hidden = false;
    panel.classList.remove('lj-panel-enter');
    void panel.offsetWidth;
    panel.classList.add('lj-panel-enter');
  }

  function renderPlaylists() {
    var grid = $('playlists-grid');
    clear(grid);
    var items = state.playlists.filter(function (pl) { return matchesQuery(pl.name); });
    $('playlists-empty').hidden = items.length > 0;
    items.forEach(function (pl) {
      var card = document.createElement('button');
      card.type = 'button';
      card.className = 'music-card';
      card.setAttribute('role', 'listitem');
      var firstTrack = pl.track_ids.length ? findTrackById(pl.track_ids[0]) : null;
      var art = document.createElement('div');
      art.className = 'card-art';
      renderArt(art, firstTrack && firstTrack.has_cover ? firstTrack.id : '', pl.name, false);
      var title = document.createElement('div');
      title.className = 'card-title';
      title.appendChild(document.createTextNode(pl.name));
      var sub = document.createElement('div');
      sub.className = 'card-sub';
      sub.appendChild(document.createTextNode(pl.track_ids.length + (pl.track_ids.length === 1 ? ' track' : ' tracks')));
      card.appendChild(art);
      card.appendChild(title);
      card.appendChild(sub);
      card.addEventListener('click', function () { openPlaylist(pl.id); });
      grid.appendChild(card);
    });
  }

  function openPlaylist(playlistId) {
    var pl = null;
    for (var i = 0; i < state.playlists.length; i++) {
      if (state.playlists[i].id === playlistId) { pl = state.playlists[i]; break; }
    }
    if (!pl) { setTab('playlists'); return; }
    state.activePlaylistId = pl.id;
    var tracks = [];
    pl.track_ids.forEach(function (tid) {
      var t = findTrackById(tid);
      if (t) { tracks.push(t); }
    });
    var first = tracks.length ? tracks[0] : null;
    renderArt($('pl-detail-cover'), first && first.has_cover ? first.id : '', pl.name, false);
    $('pl-detail-title').textContent = pl.name;
    $('pl-detail-sub').textContent = tracks.length + (tracks.length === 1 ? ' track' : ' tracks');
    var list = $('pl-detail-tracks');
    clear(list);
    tracks.forEach(function (t, idx) {
      list.appendChild(buildTrackRow(t, idx, tracks, { playlistId: pl.id }));
    });
    $('pl-play-all').onclick = function () { startQueue(tracks, 0, false); };
    $('pl-shuffle').onclick = function () { startQueue(tracks, 0, true); };
    if ($('pl-queue-add')) { $('pl-queue-add').onclick = function () { appendToQueue(tracks, pl.name); }; }
    $('pl-delete').onclick = function () {
      apiPost('/api/music/playlists', { action: 'delete', id: pl.id }).then(function (res) {
        if (res.ok) {
          loadPlaylists().then(function () { setTab('playlists'); });
        }
      });
    };
    ['albums', 'artists', 'tracks', 'playlists', 'album-detail'].forEach(function (n) {
      $('panel-' + n).hidden = true;
    });
    $('panel-playlist-detail').hidden = false;
  }

  function openPlaylistPicker(trackId) {
    state.pickerTrackId = trackId;
    var list = $('pl-picker-list');
    clear(list);
    $('pl-picker-empty').hidden = state.playlists.length > 0;
    state.playlists.forEach(function (pl) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'track-row';
      var info = document.createElement('span');
      info.className = 'track-name';
      info.appendChild(document.createTextNode(pl.name));
      btn.appendChild(info);
      btn.addEventListener('click', function () {
        apiPost('/api/music/playlists/items', {
          action: 'add', playlist_id: pl.id, track_id: state.pickerTrackId
        }).then(function () {
          $('pl-picker').hidden = true;
          loadPlaylists();
        });
      });
      list.appendChild(btn);
    });
    $('pl-picker').hidden = false;
  }

  function removeTrackFromPlaylist(playlistId, trackId) {
    apiPost('/api/music/playlists/items', {
      action: 'remove', playlist_id: playlistId, track_id: trackId
    }).then(function () {
      loadPlaylists().then(function () { openPlaylist(playlistId); });
    });
  }

  function renderLyricsInto(body) {
    if (!body) { return; }
    clear(body);
    if (!state.lyrics.found || !state.lyrics.lines.length) {
      var none = document.createElement('p');
      none.className = 'music-muted';
      none.appendChild(document.createTextNode('No lyrics found for this track.'));
      body.appendChild(none);
      return;
    }
    state.lyrics.lines.forEach(function (line, i) {
      var isSeekable = line.time != null && isFinite(Number(line.time));
      var node = document.createElement(isSeekable ? 'button' : 'p');
      node.className = 'lyric-line' + (isSeekable ? ' is-seekable' : '');
      node.setAttribute('data-idx', String(i));
      if (isSeekable) {
        node.type = 'button';
        node.addEventListener('click', function () { seekTo(Number(line.time)); });
      }
      node.appendChild(document.createTextNode(line.text || '\u2022'));
      body.appendChild(node);
    });
  }

  function renderLyrics() {
    renderLyricsInto($('lyrics-body'));
    renderLyricsInto($('np-lyrics-body'));
  }

  function highlightActiveLyric(currentTime) {
    if (!state.lyrics.synced) { return; }
    var drawerOpen = !$('lyrics-drawer').hidden;
    var npOpen = $('np-overlay') && !$('np-overlay').hidden && state.npTab === 'lyrics';
    if (!drawerOpen && !npOpen) { return; }
    var lines = state.lyrics.lines;
    var activeIdx = -1;
    for (var i = 0; i < lines.length; i++) {
      if (lines[i].time != null && lines[i].time <= currentTime + 0.15) { activeIdx = i; }
    }
    var changed = activeIdx !== state.lyrics.activeIdx;
    state.lyrics.activeIdx = activeIdx;
    ['lyrics-body', 'np-lyrics-body'].forEach(function (id) {
      var container = $(id);
      if (!container) { return; }
      var nodes = container.querySelectorAll('.lyric-line');
      for (var j = 0; j < nodes.length; j++) {
        nodes[j].classList.toggle('is-active', j === activeIdx);
        if (changed && j === activeIdx && nodes[j].scrollIntoView) {
          try { nodes[j].scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch (e) {}
        }
      }
    });
  }

  function loadLyrics(trackId) {
    state.lyrics = { found: false, synced: false, lines: [], trackId: trackId, activeIdx: -1 };
    fetch('/api/music/lyrics?id=' + encodeURIComponent(trackId), { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (state.lyrics.trackId !== trackId) { return; }
        state.lyrics = data ? { found: !!data.found, synced: !!data.synced, lines: data.lines || [], trackId: trackId, activeIdx: -1 }
          : { found: false, synced: false, lines: [], trackId: trackId, activeIdx: -1 };
        renderLyrics();
      })
      .catch(function () { renderLyrics(); });
  }

  function renderCurrent() {
    if (state.activeAlbumId) {
      openAlbum(state.activeAlbumId);
      return;
    }
    if (state.activePlaylistId !== null) {
      openPlaylist(state.activePlaylistId);
      return;
    }
    if (state.tab === 'albums') { renderAlbums(); }
    else if (state.tab === 'artists') { renderArtists(); }
    else if (state.tab === 'playlists') { renderPlaylists(); }
    else { renderTracks(); }
  }

  function renderQueueInto(list) {
    if (!list) { return; }
    clear(list);
    state.queue.forEach(function (t, i) {
      var wrap = document.createElement('div');
      wrap.className = 'queue-row-wrap';
      wrap.setAttribute('role', 'listitem');
      var row = document.createElement('button');
      row.type = 'button';
      row.className = 'track-row' + (i === state.queueIndex ? ' is-playing' : '');
      var num = document.createElement('span');
      num.className = 'track-num';
      num.appendChild(document.createTextNode(String(i + 1)));
      var info = document.createElement('span');
      info.className = 'track-info';
      var name = document.createElement('span');
      name.className = 'track-name';
      name.appendChild(document.createTextNode(t.title));
      var meta = document.createElement('span');
      meta.className = 'track-meta';
      meta.appendChild(document.createTextNode(t.artist));
      info.appendChild(name);
      info.appendChild(meta);
      var dur = document.createElement('span');
      dur.className = 'track-dur';
      dur.appendChild(document.createTextNode(t.duration > 0 ? formatTime(t.duration) : '\u2014'));
      row.appendChild(num);
      row.appendChild(info);
      row.appendChild(dur);
      row.addEventListener('click', function () { playAt(i); });
      wrap.appendChild(row);
      if (i !== state.queueIndex) {
        var rm = document.createElement('button');
        rm.type = 'button';
        rm.className = 'icon-btn queue-remove-btn';
        rm.setAttribute('aria-label', 'Remove from queue');
        rm.title = 'Remove';
        rm.appendChild(document.createTextNode('\u00d7'));
        rm.addEventListener('click', function () { removeFromQueue(i); });
        wrap.appendChild(rm);
      }
      list.appendChild(wrap);
    });
  }

  function renderQueue() {
    renderQueueInto($('queue-list'));
    renderQueueInto($('np-queue-list'));
  }

  function shuffleArray(arr) {
    var copy = arr.slice();
    for (var i = copy.length - 1; i > 0; i--) {
      var j = Math.floor(Math.random() * (i + 1));
      var tmp = copy[i];
      copy[i] = copy[j];
      copy[j] = tmp;
    }
    return copy;
  }

  function startQueue(tracks, index, forceShuffle) {
    if (!tracks || !tracks.length) { return; }
    if (forceShuffle || state.shuffle) {
      state.shuffle = true;
      $('mp-shuffle').setAttribute('aria-pressed', 'true');
      if (forceShuffle) {
        state.queue = shuffleArray(tracks);
        playAt(0);
        return;
      }
      var chosen = tracks[index];
      var rest = tracks.filter(function (_, i) { return i !== index; });
      state.queue = [chosen].concat(shuffleArray(rest));
      playAt(0);
      return;
    }
    state.queue = tracks.slice();
    playAt(index);
  }

  function updateMediaSession(track) {
    if (!('mediaSession' in navigator) || typeof MediaMetadata !== 'function') { return; }
    var art = track.has_cover ? [{ src: coverUrl(track.id, 512), sizes: '512x512', type: 'image/webp' }] : [];
    navigator.mediaSession.metadata = new MediaMetadata({
      title: track.title,
      artist: track.artist,
      album: track.album,
      artwork: art
    });
  }

  function setHiddenAttr(el, hidden) {
    if (!el) { return; }
    if (hidden) { el.setAttribute('hidden', ''); }
    else { el.removeAttribute('hidden'); }
  }

  function syncPlayButtons(playing) {
    // SVGElement lacks the HTMLElement .hidden DOM property, so toggle the HTML attribute directly.
    setHiddenAttr($('mp-icon-play'), playing);
    setHiddenAttr($('mp-icon-pause'), !playing);
    $('mp-play').setAttribute('aria-label', playing ? 'Pause' : 'Play');
    $('mp-play').setAttribute('aria-pressed', playing ? 'true' : 'false');
    setHiddenAttr($('np-icon-play'), playing);
    setHiddenAttr($('np-icon-pause'), !playing);
    if ($('np-play')) {
      $('np-play').setAttribute('aria-label', playing ? 'Pause' : 'Play');
      $('np-play').setAttribute('aria-pressed', playing ? 'true' : 'false');
    }
    if ('mediaSession' in navigator) {
      try { navigator.mediaSession.playbackState = playing ? 'playing' : 'paused'; } catch (e) {}
    }
  }

  function syncNowPlayingMeta(track) {
    if (!track) { return; }
    $('mp-title').textContent = track.title;
    $('mp-artist').textContent = track.artist + ' \u00b7 ' + track.album +
      (track.quality_badge ? (' \u00b7 ' + (track.hi_res ? 'HI-RES ' : '') + track.quality_badge) : '');
    renderArt($('mp-cover'), track.has_cover ? track.id : '', track.title, false);
    if ($('np-title')) { $('np-title').textContent = track.title; }
    if ($('np-download')) { $('np-download').href = '/media/music?id=' + encodeURIComponent(track.id) + '&download=1'; }
    if ($('np-artist')) { $('np-artist').textContent = track.artist + ' \u00b7 ' + track.album; }
    if ($('np-quality')) {
      var q = $('np-quality');
      var audioEl = activeAudio();
      var isTranscoded = !!(track.needs_transcode || (audioEl && audioEl.dataset.transcoded));
      var parts = [];
      if (track.quality_badge) {
        parts.push(track.hi_res ? ('HI-RES \u00b7 ' + track.quality_badge) : track.quality_badge);
      }
      if (isTranscoded) {
        parts.push('Transcoded (' + preferredTranscode(track).toUpperCase() + ')');
      }
      if (parts.length) {
        q.hidden = false;
        q.className = 'quality-pill' + (isTranscoded ? ' is-transcode' : (track.hi_res ? ' is-hires' : ''));
        q.textContent = parts.join(' \u00b7 ');
      } else {
        q.hidden = true;
      }
    }
    if ($('np-cover')) { renderArt($('np-cover'), track.has_cover ? track.id : '', track.title, false); }
    if ($('np-bg-img')) {
      var bg = $('np-bg-img');
      if (track.has_cover) {
        bg.src = coverUrl(track.id, 360);
        bg.hidden = false;
      } else {
        bg.removeAttribute('src');
        bg.hidden = true;
      }
    }
  }

  function playAt(index, usePreloaded) {
    if (index < 0 || index >= state.queue.length) { return; }
    cancelCrossfade();
    var track = state.queue[index];
    var canSwap = !!(usePreloaded && preloadedIndex === index && preloadedTrackId === track.id);
    if (canSwap) {
      var prev = activeAudio();
      try { prev.pause(); prev.currentTime = 0; } catch (e) {}
      audioSlot = audioSlot === 0 ? 1 : 0;
      preloadedIndex = -1;
      preloadedTrackId = '';
    }
    state.queueIndex = index;
    state.seekOffset = 0;
    state.wantPlay = true;
    var audio = activeAudio();
    $('mini-player').hidden = false;
    syncNowPlayingMeta(track);
    audio.muted = state.muted;
    audio.volume = targetVolumeFor(track);
    if (!canSwap) {
      audio.dataset.transcoded = track.needs_transcode ? '1' : '';
      audio.src = streamUrl(track.id, track.needs_transcode ? preferredTranscode(track) : '');
    }
    syncTimeUi();
    audio.play().catch(function () {});
    updateMediaSession(track);
    loadLyrics(track.id);
    renderQueue();
    renderCurrent();
    scheduleSaveState();
  }

  function nextTrack(fromEnd) {
    if (!state.queue.length) { return; }
    if (fromEnd && state.repeat === 'one') {
      var curEl = activeAudio();
      curEl.currentTime = 0;
      curEl.play().catch(function () {});
      return;
    }
    var nxtIdx = nextQueueIndex(fromEnd);
    if (nxtIdx >= 0) {
      playAt(nxtIdx, !!fromEnd);
    }
  }

  function prevTrack() {
    var audio = activeAudio();
    if (audio.currentTime > 3) {
      audio.currentTime = 0;
      return;
    }
    if (!state.queue.length) { return; }
    var target = state.queueIndex > 0 ? state.queueIndex - 1 : state.queue.length - 1;
    playAt(target, false);
  }

  function toggleShuffle() {
    state.shuffle = !state.shuffle;
    $('mp-shuffle').setAttribute('aria-pressed', state.shuffle ? 'true' : 'false');
    if ($('np-shuffle')) { $('np-shuffle').setAttribute('aria-pressed', state.shuffle ? 'true' : 'false'); }
    scheduleSaveState();
  }

  function cycleRepeat() {
    state.repeat = state.repeat === 'off' ? 'all' : (state.repeat === 'all' ? 'one' : 'off');
    ['mp', 'np'].forEach(function (prefix) {
      var btn = $(prefix + '-repeat');
      var one = $(prefix + '-repeat-one');
      if (btn) {
        btn.classList.toggle('is-active', state.repeat !== 'off');
        btn.setAttribute('aria-label', 'Repeat ' + state.repeat);
      }
      if (one) { one.hidden = state.repeat !== 'one'; }
    });
    scheduleSaveState();
  }

  function toggleMute() {
    state.muted = !state.muted;
    $('music-audio').muted = state.muted;
    if ($('music-audio-b')) { $('music-audio-b').muted = state.muted; }
    $('mp-mute').setAttribute('aria-pressed', state.muted ? 'true' : 'false');
    if ($('np-mute')) { $('np-mute').setAttribute('aria-pressed', state.muted ? 'true' : 'false'); }
  }

  function setVolume(val) {
    var vol = Math.max(0, Math.min(1, Number(val)));
    state.volume = vol;
    state.muted = vol === 0;
    var audio = activeAudio();
    if (audio) {
      audio.volume = targetVolumeFor(state.queue[state.queueIndex]);
      audio.muted = state.muted;
    }
    if ($('music-audio-b') && $('music-audio-b') !== audio) {
      $('music-audio-b').muted = state.muted;
    }
    if ($('music-audio') && $('music-audio') !== audio) {
      $('music-audio').muted = state.muted;
    }
    $('mp-volume').value = String(vol);
    if ($('np-volume')) { $('np-volume').value = String(vol); }
    $('mp-mute').setAttribute('aria-pressed', state.muted ? 'true' : 'false');
    if ($('np-mute')) { $('np-mute').setAttribute('aria-pressed', state.muted ? 'true' : 'false'); }
    scheduleSaveState();
  }

  function togglePlayPause() {
    var audio = activeAudio();
    if (!audio.src) {
      if (state.queue.length && state.queueIndex >= 0) {
        playAt(state.queueIndex, false);
      }
      return;
    }
    if (audio.paused) {
      state.wantPlay = true;
      audio.play().catch(function () {});
    } else {
      cancelCrossfade();
      state.wantPlay = false;
      audio.pause();
    }
  }

  function handleSeekInput(sliderVal) {
    var dur = effectiveDuration();
    if (dur > 0) {
      seekTo((Number(sliderVal) / 100) * dur);
    }
  }

  function wirePlayer() {
    var cfSel = $('np-crossfade');
    if (cfSel) {
      cfSel.value = String(getCrossfadeSec());
      cfSel.addEventListener('change', function () {
        try { localStorage.setItem(CROSSFADE_KEY, this.value); } catch (e) {}
      });
    }
    var rgSel = $('np-replaygain');
    if (rgSel) {
      rgSel.value = getRgMode();
      rgSel.addEventListener('change', function () {
        try { localStorage.setItem(RG_KEY, this.value); } catch (e) {}
        var curEl = activeAudio();
        if (curEl) { curEl.volume = targetVolumeFor(state.queue[state.queueIndex]); }
      });
    }
    $('mp-play').addEventListener('click', togglePlayPause);
    $('mp-next').addEventListener('click', function () { nextTrack(false); });
    $('mp-prev').addEventListener('click', prevTrack);
    $('mp-shuffle').addEventListener('click', toggleShuffle);
    $('mp-repeat').addEventListener('click', cycleRepeat);
    $('mp-mute').addEventListener('click', toggleMute);
    $('mp-volume').addEventListener('input', function () { setVolume(this.value); });
    $('mp-seek').addEventListener('input', function () { handleSeekInput(this.value); });
    if ($('mp-open-full')) { $('mp-open-full').addEventListener('click', openNowPlaying); }
    if ($('mp-expand-btn')) { $('mp-expand-btn').addEventListener('click', openNowPlaying); }
    if ($('np-close')) { $('np-close').addEventListener('click', closeNowPlaying); }
    if ($('np-play')) { $('np-play').addEventListener('click', togglePlayPause); }
    if ($('np-next')) { $('np-next').addEventListener('click', function () { nextTrack(false); }); }
    if ($('np-prev')) { $('np-prev').addEventListener('click', prevTrack); }
    if ($('np-back-10')) { $('np-back-10').addEventListener('click', function () { seekTo(effectiveCurrentTime() - 10); }); }
    if ($('np-fwd-10')) { $('np-fwd-10').addEventListener('click', function () { seekTo(effectiveCurrentTime() + 10); }); }
    if ($('np-shuffle')) { $('np-shuffle').addEventListener('click', toggleShuffle); }
    if ($('np-repeat')) { $('np-repeat').addEventListener('click', cycleRepeat); }
    if ($('np-mute')) { $('np-mute').addEventListener('click', toggleMute); }
    if ($('np-volume')) { $('np-volume').addEventListener('input', function () { setVolume(this.value); }); }
    if ($('np-seek')) { $('np-seek').addEventListener('input', function () { handleSeekInput(this.value); }); }
    if ($('np-tab-queue')) { $('np-tab-queue').addEventListener('click', function () { setNowPlayingTab('queue'); }); }
    if ($('np-tab-lyrics')) { $('np-tab-lyrics').addEventListener('click', function () { setNowPlayingTab('lyrics'); }); }
    if ($('np-add-playlist')) {
      $('np-add-playlist').addEventListener('click', function () {
        var cur = state.queue[state.queueIndex];
        if (cur) { openPlaylistPicker(cur.id); }
      });
    }
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && $('np-overlay') && !$('np-overlay').hidden && $('pl-picker').hidden) {
        closeNowPlaying();
        return;
      }
      var tag = (document.activeElement && document.activeElement.tagName || '').toUpperCase();
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'BUTTON' || tag === 'A') { return; }
      if (!state.queue.length || state.queueIndex < 0) { return; }
      if (e.key === ' ') {
        e.preventDefault();
        togglePlayPause();
      } else if (e.key === 'ArrowRight') {
        seekTo(effectiveCurrentTime() + 10);
      } else if (e.key === 'ArrowLeft') {
        seekTo(effectiveCurrentTime() - 10);
      }
    });
    $('mp-lyrics-btn').addEventListener('click', function () {
      var drawer = $('lyrics-drawer');
      drawer.hidden = !drawer.hidden;
      if (!drawer.hidden) { $('queue-drawer').hidden = true; $('mp-queue-btn').setAttribute('aria-expanded', 'false'); renderLyrics(); }
      this.setAttribute('aria-expanded', drawer.hidden ? 'false' : 'true');
    });
    $('lyrics-close').addEventListener('click', function () {
      $('lyrics-drawer').hidden = true;
      $('mp-lyrics-btn').setAttribute('aria-expanded', 'false');
    });
    $('mp-queue-btn').addEventListener('click', function () {
      var drawer = $('queue-drawer');
      drawer.hidden = !drawer.hidden;
      if (!drawer.hidden) { $('lyrics-drawer').hidden = true; $('mp-lyrics-btn').setAttribute('aria-expanded', 'false'); }
      this.setAttribute('aria-expanded', drawer.hidden ? 'false' : 'true');
    });
    $('queue-close').addEventListener('click', function () {
      $('queue-drawer').hidden = true;
      $('mp-queue-btn').setAttribute('aria-expanded', 'false');
    });
    if ($('queue-clear')) { $('queue-clear').addEventListener('click', clearQueue); }
    if ($('np-queue-clear')) { $('np-queue-clear').addEventListener('click', clearQueue); }
    if ($('artist-back-btn')) {
      $('artist-back-btn').addEventListener('click', function () {
        state.activeArtistName = '';
        setTab('artists');
      });
    }

    [$('music-audio'), $('music-audio-b')].forEach(function (el) {
      if (!el) { return; }
      el.addEventListener('play', function () { if (el === activeAudio()) { syncPlayButtons(true); } });
      el.addEventListener('pause', function () { if (el === activeAudio() && !crossfading) { syncPlayButtons(false); scheduleSaveState(); } });
      el.addEventListener('ended', function () {
        if (el !== activeAudio()) { return; }
        if (crossfading) { return; }
        nextTrack(true);
      });
      el.addEventListener('error', function () {
        if (el !== activeAudio()) { return; }
        var cur = state.queue[state.queueIndex];
        if (cur && !el.dataset.transcoded) {
          state.seekOffset = isFinite(el.currentTime) && el.currentTime > 0 ? el.currentTime : 0;
          el.dataset.transcoded = '1';
          syncNowPlayingMeta(cur);
          el.src = streamUrl(cur.id, preferredTranscode(cur), state.seekOffset);
          if (state.wantPlay) {
            el.play().catch(function () {});
          }
        }
      });
      el.addEventListener('loadedmetadata', function () { if (el === activeAudio()) { syncTimeUi(); } });
      el.addEventListener('durationchange', function () { if (el === activeAudio()) { syncTimeUi(); } });
      el.addEventListener('timeupdate', function () { if (el === activeAudio()) { syncTimeUi(); } });
    });

    if ('mediaSession' in navigator) {
      try {
        navigator.mediaSession.setActionHandler('play', function () {
          var a = activeAudio();
          state.wantPlay = true;
          if (!a.src && state.queue.length && state.queueIndex >= 0) { playAt(state.queueIndex, false); }
          else { a.play().catch(function () {}); }
        });
        navigator.mediaSession.setActionHandler('pause', function () { cancelCrossfade(); state.wantPlay = false; activeAudio().pause(); });
        navigator.mediaSession.setActionHandler('previoustrack', prevTrack);
        navigator.mediaSession.setActionHandler('nexttrack', function () { nextTrack(false); });
        navigator.mediaSession.setActionHandler('seekto', function (details) {
          if (details && typeof details.seekTime === 'number') { seekTo(details.seekTime); }
        });
      } catch (e) { /* unsupported action */ }
    }
  }

  function loadPlaylists() {
    return fetch('/api/music/playlists', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) { return; }
        state.playlists = data.playlists || [];
        if (state.tab === 'playlists' || state.activePlaylistId !== null) { renderCurrent(); }
      })
      .catch(function () {});
  }

  function loadMusicState() {
    return fetch('/api/music/state', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data || !data.state) { return; }
        var st = data.state;
        state.shuffle = !!st.shuffle;
        state.repeat = st.repeat_mode || 'off';
        state.volume = typeof st.volume === 'number' ? st.volume : 1;
        activeAudio().volume = targetVolumeFor(state.queue[state.queueIndex]);
        $('mp-volume').value = String(state.volume);
        if ($('np-volume')) { $('np-volume').value = String(state.volume); }
        $('mp-shuffle').setAttribute('aria-pressed', state.shuffle ? 'true' : 'false');
        if ($('np-shuffle')) { $('np-shuffle').setAttribute('aria-pressed', state.shuffle ? 'true' : 'false'); }
        ['mp', 'np'].forEach(function (prefix) {
          var rb = $(prefix + '-repeat');
          var ro = $(prefix + '-repeat-one');
          if (rb) {
            rb.classList.toggle('is-active', state.repeat !== 'off');
            rb.setAttribute('aria-label', 'Repeat ' + state.repeat);
          }
          if (ro) { ro.hidden = state.repeat !== 'one'; }
        });
        if (st.last_track_id) {
          var t = findTrackById(st.last_track_id);
          if (t) {
            state.queue = [t];
            state.queueIndex = 0;
            state.wantPlay = false;
            state.seekOffset = 0;
            $('mini-player').hidden = false;
            syncNowPlayingMeta(t);
            syncTimeUi();
            renderQueue();
            loadLyrics(t.id);
          }
        }
      })
      .catch(function () {});
  }

  function loadLibrary() {
    fetch('/api/music/library', { credentials: 'same-origin' })
      .then(function (r) {
        if (r.status === 401) {
          $('music-gate').hidden = false;
          $('music-main').hidden = true;
          return null;
        }
        return r.json();
      })
      .then(function (data) {
        if (!data) { return; }
        state.tracks = data.tracks || [];
        state.albums = data.albums || [];
        state.artists = data.artists || [];
        state.hasMusicDirs = !!data.has_music_dirs;
        $('music-gate').hidden = true;
        $('music-main').hidden = false;
        syncGliders(true);
        $('music-counts').textContent =
          state.albums.length + (state.albums.length === 1 ? ' album' : ' albums') +
          ' \u00b7 ' + state.artists.length + (state.artists.length === 1 ? ' artist' : ' artists') +
          ' \u00b7 ' + state.tracks.length + (state.tracks.length === 1 ? ' track' : ' tracks');
        $('music-empty').hidden = state.tracks.length > 0;
        renderCurrent();
        loadPlaylists();
        if (!state.stateLoaded) {
          state.stateLoaded = true;
          loadMusicState();
        }
      })
      .catch(function () {
        $('music-counts').textContent = 'Could not load music library.';
      });
  }

  function loadSession() {
    fetch('/api/config', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (cfg) {
        if (cfg && $('nav-books')) { $('nav-books').hidden = !cfg.has_books; }
        syncGliders(true);
      })
      .catch(function () {});
    fetch('/api/auth/session', { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data && data.preferences) { applyTheme(data.preferences); }
        if (data && data.user) {
          var name = data.user.display_name || data.user.username || '';
          $('music-who-name').textContent = name;
          $('music-who-avatar').textContent = (name || '?').charAt(0).toUpperCase();
          $('music-who').hidden = false;
        }
        if (data && data.is_admin) { $('music-admin-link').hidden = false; }
      })
      .catch(function () {});
  }

  function rescanMusic() {
    var btn = $('music-rescan-btn');
    if (btn) {
      btn.disabled = true;
      btn.classList.add('is-spinning');
    }
    $('music-counts').textContent = 'Rescanning library\u2026';
    apiPost('/api/rescan', {}).then(function (res) {
      if (!res.ok) {
        $('music-counts').textContent = (res.data && res.data.error) || 'Could not rescan library.';
        if (btn) { btn.disabled = false; btn.classList.remove('is-spinning'); }
        return;
      }
      setTimeout(function () {
        loadLibrary();
        if (btn) { btn.disabled = false; btn.classList.remove('is-spinning'); }
      }, 1200);
    }).catch(function () {
      $('music-counts').textContent = 'Could not rescan library.';
      if (btn) { btn.disabled = false; btn.classList.remove('is-spinning'); }
    });
  }

  function wireNowPlayingDrag() {
    var overlay = $('np-overlay');
    if (!overlay) { return; }
    var handle = overlay.querySelector('.np-topbar');
    if (!handle) { return; }
    var startY = null;
    var dy = 0;
    handle.addEventListener('pointerdown', function (e) {
      if (e.target && e.target.closest && e.target.closest('button')) { return; }
      startY = e.clientY;
      dy = 0;
      overlay.style.transition = 'none';
      if (handle.setPointerCapture) { try { handle.setPointerCapture(e.pointerId); } catch (err) {} }
    });
    handle.addEventListener('pointermove', function (e) {
      if (startY === null) { return; }
      dy = Math.max(0, e.clientY - startY);
      overlay.style.transform = 'translate3d(0,' + dy + 'px,0)';
      overlay.style.opacity = String(Math.max(0.45, 1 - dy / 420));
    });
    function finish() {
      if (startY === null) { return; }
      var shouldClose = dy > 110;
      startY = null;
      overlay.style.transition = '';
      overlay.style.transform = '';
      overlay.style.opacity = '';
      dy = 0;
      if (shouldClose) { closeNowPlaying(); }
    }
    handle.addEventListener('pointerup', finish);
    handle.addEventListener('pointercancel', finish);
  }

  document.addEventListener('DOMContentLoaded', function () {
    initHeader();
    wireNowPlayingDrag();
    $('tab-albums').addEventListener('click', function () { setTab('albums'); });
    $('tab-artists').addEventListener('click', function () { setTab('artists'); });
    $('tab-tracks').addEventListener('click', function () { setTab('tracks'); });
    $('tab-playlists').addEventListener('click', function () { setTab('playlists'); });
    if ($('music-rescan-btn')) { $('music-rescan-btn').addEventListener('click', rescanMusic); }
    $('album-back').addEventListener('click', function () {
      state.activeAlbumId = '';
      $('panel-album-detail').hidden = true;
      setTab(state.tab);
    });
    $('pl-detail-back').addEventListener('click', function () {
      state.activePlaylistId = null;
      $('panel-playlist-detail').hidden = true;
      setTab('playlists');
    });
    $('pl-picker-close').addEventListener('click', function () { $('pl-picker').hidden = true; });
    $('pl-picker').addEventListener('click', function (e) {
      if (e.target === $('pl-picker')) { $('pl-picker').hidden = true; }
    });
    $('playlist-create-form').addEventListener('submit', function (e) {
      e.preventDefault();
      var input = $('playlist-new-name');
      var name = input.value.trim();
      if (!name) { return; }
      apiPost('/api/music/playlists', { action: 'create', name: name }).then(function (res) {
        if (res.ok) {
          input.value = '';
          loadPlaylists();
        }
      });
    });
    $('music-search-input').addEventListener('input', function () {
      state.query = this.value.trim().toLowerCase();
      renderCurrent();
    });
    $('music-search-form').addEventListener('submit', function (e) { e.preventDefault(); });
    wirePlayer();
    loadSession();
    loadLibrary();
  });
})();
