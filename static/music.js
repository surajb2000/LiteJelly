/* LiteJelly Music library & persistent mini-player (no build step, DOM APIs only). */
(function () {
  'use strict';

  var state = {
    tracks: [],
    albums: [],
    artists: [],
    playlists: [],
    query: '',
    formatFilter: 'all', // all | lossless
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
  var npTransition = null;

  function prefersReducedMotion() {
    return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function hasValidRect(r) {
    return !!(r && r.width > 4 && r.height > 4);
  }

  function cancelNpTransition() {
    if (!npTransition) { return; }
    var t = npTransition;
    npTransition = null;
    if (t.timer) { clearTimeout(t.timer); }
    t.anims.forEach(function (a) { try { a.cancel(); } catch (err) {} });
    if (t.ghost && t.ghost.parentNode) { t.ghost.parentNode.removeChild(t.ghost); }
    if ($('np-cover')) { $('np-cover').classList.remove('is-art-morphing'); $('np-cover').style.transform = ''; }
    if ($('mp-cover')) { $('mp-cover').classList.remove('is-art-morphing'); }
    var ov = $('np-overlay');
    if (ov) {
      ov.style.transition = '';
      ov.style.transform = '';
      ov.style.opacity = '';
    }
  }

  function buildArtGhost(sourceEl, rect) {
    var ghost = document.createElement('div');
    ghost.className = 'np-art-ghost lj-img-outline';
    ghost.setAttribute('aria-hidden', 'true');
    ghost.style.left = rect.left + 'px';
    ghost.style.top = rect.top + 'px';
    ghost.style.width = rect.width + 'px';
    ghost.style.height = rect.height + 'px';
    if (sourceEl) {
      Array.prototype.forEach.call(sourceEl.childNodes, function (node) {
        ghost.appendChild(node.cloneNode(true));
      });
    }
    document.body.appendChild(ghost);
    return ghost;
  }

  function flipTransform(fromRect, toRect) {
    var dx = fromRect.left - toRect.left;
    var dy = fromRect.top - toRect.top;
    var sx = fromRect.width / toRect.width;
    var sy = fromRect.height / toRect.height;
    return {
      transform: 'translate3d(' + dx.toFixed(1) + 'px,' + dy.toFixed(1) + 'px,0) scale(' + sx.toFixed(4) + ',' + sy.toFixed(4) + ')',
      sx: Math.max(sx, 0.08)
    };
  }

  function $(id) { return document.getElementById(id); }

  function clear(node) {
    var sh = shell();
    if (sh && sh.clear) { sh.clear(node); return; }
    while (node && node.firstChild) { node.removeChild(node.firstChild); }
  }

  function shell() { return (window.LiteJelly && window.LiteJelly.shell) || null; }

  function formatTime(sec) {
    var sh = shell();
    return sh ? sh.formatTime(sec) : '0:00';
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
  var VIZ_KEY = 'litejelly_music_viz';
  var audioSlot = 0; // 0 => #music-audio, 1 => #music-audio-b
  var preloadedIndex = -1;
  var preloadedTrackId = '';
  var crossfading = false;
  var crossfadeRaf = 0;
  var crossfadeFromEl = null;
  var crossfadeToEl = null;
  var crossfadeToIndex = -1;

  // Lazy Web Audio API graph: GainNode (supports positive ReplayGain & iOS crossfade) ->
  // DynamicsCompressorNode safety limiter -> AnalyserNode (live visualizer) -> destination.
  var wa = { ctx: null, ready: false, failed: false, gains: [null, null], analyser: null, data: null, raf: 0, bars: [] };

  function ensureWebAudio() {
    if (wa.ready) {
      if (wa.ctx && wa.ctx.state === 'suspended') {
        try { wa.ctx.resume(); } catch (e) {}
      }
      return true;
    }
    if (wa.failed) { return false; }
    var Ctor = window.AudioContext || window.webkitAudioContext;
    var a0 = $('music-audio');
    var a1 = $('music-audio-b');
    if (!Ctor || !a0 || !a1) { wa.failed = true; return false; }
    try {
      var ctx = new Ctor();
      var limiter = ctx.createDynamicsCompressor();
      limiter.threshold.value = -1.5;
      limiter.knee.value = 6;
      limiter.ratio.value = 12;
      limiter.attack.value = 0.003;
      limiter.release.value = 0.12;
      var analyser = ctx.createAnalyser();
      analyser.fftSize = 64;
      analyser.smoothingTimeConstant = 0.78;
      limiter.connect(analyser);
      analyser.connect(ctx.destination);
      [a0, a1].forEach(function (el, idx) {
        var src = ctx.createMediaElementSource(el);
        var g = ctx.createGain();
        src.connect(g);
        g.connect(limiter);
        wa.gains[idx] = g;
        el.volume = 1;
      });
      wa.ctx = ctx;
      wa.analyser = analyser;
      wa.data = new Uint8Array(analyser.frequencyBinCount);
      wa.ready = true;
      if (ctx.state === 'suspended') { try { ctx.resume(); } catch (e) {} }
      return true;
    } catch (e) {
      wa.failed = true;
      return false;
    }
  }

  function slotIndexFor(el) {
    return el === $('music-audio-b') ? 1 : 0;
  }

  function setElementGain(el, gainVal) {
    if (!el) { return; }
    var val = Math.max(0, Math.min(4, Number(gainVal) || 0));
    if (wa.ready && wa.gains[slotIndexFor(el)]) {
      wa.gains[slotIndexFor(el)].gain.value = state.muted ? 0 : val;
      try { el.volume = 1; } catch (e) {}
    } else {
      try { el.volume = Math.max(0, Math.min(1, val)); } catch (e) {}
    }
  }

  function getElementGain(el) {
    if (!el) { return 0; }
    if (wa.ready && wa.gains[slotIndexFor(el)]) {
      return wa.gains[slotIndexFor(el)].gain.value;
    }
    return el.volume;
  }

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

  function isVizEnabled() {
    try { return localStorage.getItem(VIZ_KEY) !== '0'; } catch (e) { return true; }
  }

  function initVizBars() {
    var host = $('np-viz');
    if (!host || wa.bars.length) { return; }
    clear(host);
    for (var i = 0; i < 24; i++) {
      var bar = document.createElement('span');
      host.appendChild(bar);
      wa.bars.push(bar);
    }
    host.hidden = !isVizEnabled();
  }

  function stopVizLoop() {
    if (wa.raf) { cancelAnimationFrame(wa.raf); wa.raf = 0; }
    var host = $('np-viz');
    if (host) { host.classList.add('is-idle'); }
  }

  function startVizLoop() {
    initVizBars();
    var host = $('np-viz');
    if (!host || !isVizEnabled() || ($('np-overlay') && $('np-overlay').hidden)) {
      stopVizLoop();
      return;
    }
    var a = activeAudio();
    if (!a || a.paused) {
      stopVizLoop();
      return;
    }
    host.hidden = false;
    host.classList.remove('is-idle');
    if (wa.raf) { return; }
    function tick() {
      var curA = activeAudio();
      if (!curA || curA.paused || !isVizEnabled() || ($('np-overlay') && $('np-overlay').hidden)) {
        stopVizLoop();
        return;
      }
      if (wa.ready && wa.analyser && wa.data) {
        wa.analyser.getByteFrequencyData(wa.data);
        for (var i = 0; i < wa.bars.length; i++) {
          var v = wa.data[Math.min(wa.data.length - 1, i)] / 255;
          wa.bars[i].style.height = Math.max(4, Math.round(v * 24)) + 'px';
          wa.bars[i].style.opacity = (0.35 + v * 0.65).toFixed(2);
        }
      }
      wa.raf = requestAnimationFrame(tick);
    }
    wa.raf = requestAnimationFrame(tick);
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
    // Web Audio GainNode + limiter safely allows positive ReplayGain boosts up to +12 dB (4x).
    var maxLin = wa.ready ? 4 : 1;
    return Math.max(0.1, Math.min(maxLin, lin));
  }

  function targetVolumeFor(track) {
    var cap = wa.ready ? 4 : 1;
    return Math.max(0, Math.min(cap, state.volume * rgMultiplier(track)));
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
    if (a) { setElementGain(a, targetVolumeFor(state.queue[state.queueIndex])); }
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
    setElementGain(sb, 0);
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
    ensureWebAudio();
    crossfading = true;
    crossfadeFromEl = outEl;
    crossfadeToEl = inEl;
    crossfadeToIndex = nxtIdx;

    var outBase = getElementGain(outEl);
    var inTarget = targetVolumeFor(nxt);
    inEl.muted = state.muted;
    setElementGain(inEl, 0);
    inEl.play().catch(function () {
      cancelCrossfade();
    });

    var startAt = performance.now();
    var durationMs = Math.max(500, fadeSec * 1000);
    function step(now) {
      if (!crossfading) { return; }
      var t = Math.max(0, Math.min(1, (now - startAt) / durationMs));
      // Equal-power curve keeps perceived loudness steady through the overlap.
      setElementGain(outEl, outBase * Math.cos(t * Math.PI * 0.5));
      setElementGain(inEl, inTarget * Math.sin(t * Math.PI * 0.5));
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
      setElementGain(inEl, targetVolumeFor(nxt));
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
    if ($('mp-progress-fill')) { $('mp-progress-fill').style.width = pct + '%'; }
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
    var sh = shell();
    if (sh) { sh.glidePill(host, null, instant); }
  }

  function syncGliders(instant) {
    var sh = shell();
    if (sh) { sh.syncGliders('.music-seg', instant); }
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
    // Desktop shows both Synced Lyrics (top) and Up Next (bottom) simultaneously;
    // mobile toggles via .is-mobile-hidden.
    if ($('np-queue-panel')) {
      $('np-queue-panel').hidden = false;
      $('np-queue-panel').classList.toggle('is-mobile-hidden', !qActive);
    }
    if ($('np-lyrics-panel')) {
      $('np-lyrics-panel').hidden = false;
      $('np-lyrics-panel').classList.toggle('is-mobile-hidden', qActive);
    }
    syncGliders(false);
    renderLyrics();
  }

  function setMobileNowPlayingView(view) {
    var overlay = $('np-overlay');
    if (!overlay) { return; }
    var next = (view === 'lyrics' || view === 'queue') ? view : 'player';
    overlay.dataset.mobileView = next;
    if ($('np-mob-lyrics')) {
      $('np-mob-lyrics').classList.toggle('is-active', next === 'lyrics');
      $('np-mob-lyrics').setAttribute('aria-pressed', next === 'lyrics' ? 'true' : 'false');
    }
    if ($('np-mob-queue')) {
      $('np-mob-queue').classList.toggle('is-active', next === 'queue');
      $('np-mob-queue').setAttribute('aria-pressed', next === 'queue' ? 'true' : 'false');
    }
    if (next === 'lyrics') {
      renderLyrics();
      setTimeout(function () { highlightActiveLyric(effectiveCurrentTime()); }, 0);
    }
  }

  function openNowPlaying() {
    if (!state.queue.length || state.queueIndex < 0) { return; }
    var overlay = $('np-overlay');
    var wasOpen = !overlay.hidden && !(npTransition && npTransition.kind === 'close');
    if (wasOpen) { return; }
    cancelNpTransition();

    var mpCover = $('mp-cover');
    var npCover = $('np-cover');
    var mpRect = mpCover ? mpCover.getBoundingClientRect() : null;

    $('queue-drawer').hidden = true;
    $('lyrics-drawer').hidden = true;
    if ($('mp-queue-btn')) { $('mp-queue-btn').setAttribute('aria-expanded', 'false'); }
    if ($('mp-lyrics-btn')) { $('mp-lyrics-btn').setAttribute('aria-expanded', 'false'); }
    if ($('np-settings-pop')) { $('np-settings-pop').hidden = true; }
    if ($('np-settings-btn')) { $('np-settings-btn').setAttribute('aria-expanded', 'false'); }
    setMobileNowPlayingView('player');
    overlay.hidden = false;
    document.documentElement.classList.add('np-scroll-lock');
    document.body.style.overflow = 'hidden';
    if ($('np-queue-panel')) { $('np-queue-panel').hidden = false; }
    if ($('np-lyrics-panel')) { $('np-lyrics-panel').hidden = false; }
    renderLyrics();
    initVizBars();
    startVizLoop();
    syncLikeButton(state.queue[state.queueIndex]);
    syncGliders(true);
    syncTimeUi();

    if (prefersReducedMotion() || typeof overlay.animate !== 'function') { return; }
    overlay.style.transition = 'none';
    overlay.style.transform = 'none';
    var npRect = npCover ? npCover.getBoundingClientRect() : null;
    overlay.style.transform = '';
    var ease = 'cubic-bezier(0.22, 1, 0.36, 1)';
    var dur = 360;
    var anims = [];
    var ghost = null;

    if (hasValidRect(mpRect) && hasValidRect(npRect)) {
      ghost = buildArtGhost(npCover, npRect);
      var fromT = flipTransform(mpRect, npRect);
      var smallRad = Math.round(8 / fromT.sx) + 'px';
      npCover.classList.add('is-art-morphing');
      mpCover.classList.add('is-art-morphing');
      anims.push(ghost.animate([
        { transform: fromT.transform, borderRadius: smallRad, boxShadow: '0 8px 22px rgba(0, 0, 0, 0.35)' },
        { transform: 'translate3d(0,0,0) scale(1,1)', borderRadius: '16px', boxShadow: '0 22px 54px rgba(0, 0, 0, 0.55)' }
      ], { duration: dur, easing: ease, fill: 'both' }));
    }

    var sheetAnim = overlay.animate([
      { opacity: 0, transform: 'translate3d(0, 32px, 0)', offset: 0 },
      { opacity: 0.92, transform: 'translate3d(0, 10px, 0)', offset: 0.45 },
      { opacity: 1, transform: 'translate3d(0, 0, 0)', offset: 1 }
    ], { duration: dur, easing: ease, fill: 'both' });
    anims.push(sheetAnim);

    var token = { kind: 'open', anims: anims, ghost: ghost, timer: null };
    npTransition = token;
    var done = function () {
      if (npTransition !== token) { return; }
      cancelNpTransition();
    };
    sheetAnim.onfinish = done;
    token.timer = setTimeout(done, dur + 80);
  }

  function closeNowPlaying() {
    var overlay = $('np-overlay');
    if (overlay.hidden || (npTransition && npTransition.kind === 'close')) { return; }
    stopVizLoop();
    if ($('np-settings-pop')) { $('np-settings-pop').hidden = true; }
    if ($('np-settings-btn')) { $('np-settings-btn').setAttribute('aria-expanded', 'false'); }

    var startTransform = overlay.style.transform || 'translate3d(0, 0, 0)';
    var startOpacity = overlay.style.opacity !== '' ? overlay.style.opacity : '1';
    var draggedMatch = startTransform.match(/translate3d\([^,]+,\s*([-\d.]+)px/);
    var startDy = draggedMatch ? Math.max(0, parseFloat(draggedMatch[1]) || 0) : 0;

    var npCover = $('np-cover');
    var mpCover = $('mp-cover');
    var npRect = npCover ? npCover.getBoundingClientRect() : null;
    var mpRect = mpCover ? mpCover.getBoundingClientRect() : null;

    cancelNpTransition();

    if (prefersReducedMotion() || typeof overlay.animate !== 'function') {
      overlay.hidden = true;
      document.documentElement.classList.remove('np-scroll-lock');
      document.body.style.overflow = '';
      return;
    }

    var ease = 'cubic-bezier(0.32, 0, 0.2, 1)';
    var dur = 300;
    var anims = [];
    var ghost = null;
    overlay.style.transition = 'none';

    if (hasValidRect(npRect) && hasValidRect(mpRect)) {
      ghost = buildArtGhost(npCover, npRect);
      var toT = flipTransform(mpRect, npRect);
      var smallRad = Math.round(8 / toT.sx) + 'px';
      npCover.classList.add('is-art-morphing');
      mpCover.classList.add('is-art-morphing');
      anims.push(ghost.animate([
        { transform: 'translate3d(0,0,0) scale(1,1)', borderRadius: '16px', boxShadow: '0 22px 54px rgba(0, 0, 0, 0.55)' },
        { transform: toT.transform, borderRadius: smallRad, boxShadow: '0 8px 22px rgba(0, 0, 0, 0.35)' }
      ], { duration: dur, easing: ease, fill: 'both' }));
    }

    var endDy = Math.max(startDy + 56, 72);
    var sheetAnim = overlay.animate([
      { opacity: Number(startOpacity), transform: 'translate3d(0, ' + startDy.toFixed(1) + 'px, 0)', offset: 0 },
      { opacity: 0.25, transform: 'translate3d(0, ' + (startDy + (endDy - startDy) * 0.55).toFixed(1) + 'px, 0)', offset: 0.55 },
      { opacity: 0, transform: 'translate3d(0, ' + endDy.toFixed(1) + 'px, 0)', offset: 1 }
    ], { duration: dur, easing: ease, fill: 'both' });
    anims.push(sheetAnim);

    var token = { kind: 'close', anims: anims, ghost: ghost, timer: null };
    npTransition = token;
    var done = function () {
      if (npTransition !== token) { return; }
      overlay.hidden = true;
      document.documentElement.classList.remove('np-scroll-lock');
      document.body.style.overflow = '';
      cancelNpTransition();
    };
    sheetAnim.onfinish = done;
    token.timer = setTimeout(done, dur + 80);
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
    var sh = shell();
    if (sh) {
      sh.initHeaderNav({ activeHref: '/music', segSelector: '.music-seg' });
      sh.installSpatialNav('#music-main');
    }
  }

  function applyTheme(prefs) {
    var sh = shell();
    if (sh) { sh.applyTheme(prefs); }
  }

  function setTab(tab) {
    state.tab = tab;
    state.activeAlbumId = '';
    state.activeArtistName = '';
    state.activePlaylistId = null;
    $('panel-album-detail').hidden = true;
    $('panel-playlist-detail').hidden = true;
    ['tracks', 'songs', 'albums', 'artists', 'playlists'].forEach(function (name) {
      var active = name === tab;
      var btn = $('tab-' + name);
      if (btn) {
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
      }
      var panel = $('panel-' + name);
      if (panel) { panel.hidden = !active; }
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
    var sh = shell();
    if (sh && sh.apiPost) { return sh.apiPost(url, body); }
    return fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-LiteJelly-Request': '1' },
      body: JSON.stringify(body || {})
    }).then(function (r) { return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, status: r.status, data: d }; }); });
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

  function makeEqNode(paused) {
    var eq = document.createElement('span');
    eq.className = 'lj-eq' + (paused ? ' is-paused' : '');
    eq.setAttribute('aria-label', paused ? 'Paused' : 'Playing');
    for (var i = 0; i < 3; i++) { eq.appendChild(document.createElement('span')); }
    return eq;
  }

  function formatShortQualityBadge(track) {
    if (!track || !track.quality_badge) { return ''; }
    var raw = String(track.quality_badge);
    var m = raw.match(/(\d+)-bit\/(\d+(?:\.\d+)?)\s*kHz\s*([A-Z0-9]+)/i);
    if (m) {
      var rate = m[2].replace(/\.0$/, '');
      return m[3].toUpperCase() + ' ' + m[1] + '/' + rate;
    }
    var parts = raw.trim().split(/\s+/);
    return parts[parts.length - 1].toUpperCase();
  }

  function buildTrackRow(track, idx, listForQueue, opts) {
    var wrap = document.createElement('div');
    var current = state.queue[state.queueIndex];
    var isCurrent = !!(current && current.id === track.id);
    wrap.className = 'track-row-wrap' + (isCurrent ? ' is-playing' : '');
    wrap.setAttribute('role', 'listitem');
    var showThumb = !(opts && opts.hideThumb);
    var row = document.createElement('button');
    row.type = 'button';
    row.className = 'track-row' + (showThumb ? '' : ' is-no-thumb');

    var num = document.createElement('span');
    num.className = 'track-num';
    if (isCurrent) {
      var aEl = activeAudio();
      num.appendChild(makeEqNode(!aEl || aEl.paused));
    } else {
      num.appendChild(document.createTextNode(track.track_no > 0 ? String(track.track_no) : String(idx + 1)));
    }

    row.appendChild(num);
    if (showThumb) {
      var thumb = document.createElement('span');
      thumb.className = 'track-thumb';
      thumb.setAttribute('aria-hidden', 'true');
      if (track.has_cover) {
        var timg = document.createElement('img');
        timg.src = coverUrl(track.id, 96);
        timg.alt = '';
        timg.loading = 'lazy';
        timg.onerror = function () {
          clear(thumb);
          thumb.appendChild(document.createTextNode((track.title || '?').charAt(0).toUpperCase()));
        };
        thumb.appendChild(timg);
      } else {
        thumb.appendChild(document.createTextNode((track.title || '?').charAt(0).toUpperCase()));
      }
      row.appendChild(thumb);
    }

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

    var right = document.createElement('span');
    right.className = 'track-right';
    var shortBadge = formatShortQualityBadge(track);
    if (shortBadge) {
      var pill = document.createElement('span');
      pill.className = 'track-fmt-pill';
      pill.title = track.hi_res ? ('HI-RES \u00b7 ' + track.quality_badge) : track.quality_badge;
      pill.appendChild(document.createTextNode(shortBadge));
      right.appendChild(pill);
    }
    if (track.needs_transcode) {
      var tc = document.createElement('span');
      tc.className = 'track-fmt-pill is-transcode';
      tc.appendChild(document.createTextNode('Transcode'));
      right.appendChild(tc);
    }
    var dur = document.createElement('span');
    dur.className = 'track-dur';
    dur.appendChild(document.createTextNode(track.duration > 0 ? formatTime(track.duration) : '\u2014'));
    right.appendChild(dur);

    row.appendChild(info);
    row.appendChild(right);
    row.addEventListener('click', function () {
      startQueue(listForQueue, idx, false);
    });
    wrap.appendChild(row);

    var actions = document.createElement('div');
    actions.className = 'track-actions';
    var act = document.createElement('button');
    act.type = 'button';
    act.className = 'track-act';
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
      nextBtn.className = 'track-act track-next-btn';
      nextBtn.setAttribute('aria-label', 'Play next');
      nextBtn.title = 'Play next';
      var nsvg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      nsvg.setAttribute('viewBox', '0 0 24 24');
      nsvg.setAttribute('width', '18');
      nsvg.setAttribute('height', '18');
      nsvg.setAttribute('fill', 'none');
      nsvg.setAttribute('stroke', 'currentColor');
      nsvg.setAttribute('stroke-width', '2');
      nsvg.setAttribute('stroke-linecap', 'round');
      nsvg.setAttribute('stroke-linejoin', 'round');
      nsvg.setAttribute('aria-hidden', 'true');
      var path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('d', 'M3 6h12M3 12h12M3 18h7');
      var tri = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      tri.setAttribute('d', 'M16 14l5 3-5 3z');
      tri.setAttribute('fill', 'currentColor');
      tri.setAttribute('stroke', 'none');
      nsvg.appendChild(path);
      nsvg.appendChild(tri);
      nextBtn.appendChild(nsvg);
      nextBtn.addEventListener('click', function () { playNext(track); });
      actions.appendChild(nextBtn);

      act.setAttribute('aria-label', 'Add to playlist');
      act.title = 'Add to playlist';
      var psvg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      psvg.setAttribute('viewBox', '0 0 24 24');
      psvg.setAttribute('width', '18');
      psvg.setAttribute('height', '18');
      psvg.setAttribute('fill', 'none');
      psvg.setAttribute('stroke', 'currentColor');
      psvg.setAttribute('stroke-width', '2');
      psvg.setAttribute('stroke-linecap', 'round');
      psvg.setAttribute('stroke-linejoin', 'round');
      psvg.setAttribute('aria-hidden', 'true');
      var p1 = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      p1.setAttribute('d', 'M3 6h11M3 12h11M3 18h7');
      var p2 = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      p2.setAttribute('d', 'M18 14v6M15 17h6');
      psvg.appendChild(p1);
      psvg.appendChild(p2);
      act.appendChild(psvg);
      act.addEventListener('click', function () { openPlaylistPicker(track.id); });
    }
    actions.appendChild(act);
    wrap.appendChild(actions);
    return wrap;
  }

  function buildAlbumCard(alb) {
    var card = document.createElement('button');
    card.type = 'button';
    card.className = 'music-card';
    card.setAttribute('role', 'listitem');
    var art = document.createElement('div');
    art.className = 'card-art lj-img-outline';
    renderArt(art, alb.cover_track_id, alb.title, false);
    var firstTr = state.tracks.find(function (t) { return t.album_id === alb.id; });
    if (firstTr && firstTr.quality_badge) {
      var tag = document.createElement('span');
      tag.className = 'card-fmt-tag';
      tag.textContent = firstTr.lossless ? (firstTr.hi_res ? 'HI-RES' : 'FLAC') : firstTr.quality_badge.split(' ').pop();
      art.appendChild(tag);
    }
    var title = document.createElement('div');
    title.className = 'card-title';
    title.textContent = alb.title;
    var sub = document.createElement('div');
    sub.className = 'card-sub';
    sub.textContent = alb.artist + (alb.year ? ' \u00b7 ' + alb.year : '');
    card.appendChild(art);
    card.appendChild(title);
    card.appendChild(sub);
    card.addEventListener('click', function () { openAlbum(alb.id); });
    return card;
  }

  function buildArtistCard(artist, compact) {
    var card = document.createElement('button');
    card.type = 'button';
    card.className = 'music-card' + (compact ? ' music-artist-card' : '');
    card.setAttribute('role', 'listitem');
    var art = document.createElement('div');
    art.className = 'card-art is-round lj-img-outline';
    renderArt(art, artist.cover_track_id, artist.name, true);
    var title = document.createElement('div');
    title.className = 'card-title';
    title.textContent = artist.name;
    var sub = document.createElement('div');
    sub.className = 'card-sub';
    sub.textContent = compact
      ? (artist.album_count + (artist.album_count === 1 ? ' album' : ' albums'))
      : (artist.album_count + (artist.album_count === 1 ? ' album' : ' albums') +
        ' \u00b7 ' + artist.track_count + (artist.track_count === 1 ? ' track' : ' tracks'));
    card.appendChild(art);
    card.appendChild(title);
    card.appendChild(sub);
    card.addEventListener('click', function () {
      setTab('albums');
      state.activeArtistName = artist.name;
      renderAlbums();
    });
    return card;
  }

  function buildPlaylistCard(pl) {
    var card = document.createElement('button');
    card.type = 'button';
    card.className = 'music-card';
    card.setAttribute('role', 'listitem');
    var art = document.createElement('div');
    art.className = 'card-art lj-img-outline';
    renderPlaylistArt(art, pl.track_ids, pl.name);
    var title = document.createElement('div');
    title.className = 'card-title';
    title.textContent = pl.name;
    var sub = document.createElement('div');
    sub.className = 'card-sub';
    var n = (pl.track_ids || []).length;
    sub.textContent = n + (n === 1 ? ' track' : ' tracks');
    card.appendChild(art);
    card.appendChild(title);
    card.appendChild(sub);
    card.addEventListener('click', function () { openPlaylist(pl.id); });
    return card;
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
    state.albums.filter(function (alb) {
      if (state.activeArtistName && alb.artist.toLowerCase() !== state.activeArtistName.toLowerCase()) {
        return false;
      }
      return matchesQuery(alb.title) || matchesQuery(alb.artist);
    }).forEach(function (alb) { grid.appendChild(buildAlbumCard(alb)); });
  }

  function renderArtists() {
    var grid = $('artists-grid');
    clear(grid);
    state.artists.filter(function (art) { return matchesQuery(art.name); })
      .forEach(function (artist) { grid.appendChild(buildArtistCard(artist, false)); });
  }

  function matchesFormatFilter(track) {
    if (state.formatFilter === 'lossless') { return !!track.lossless; }
    return true;
  }

  function renderSpotlight() {
    var box = $('music-spotlight');
    if (!box) { return; }
    if (state.query || !state.albums.length) {
      box.hidden = true;
      return;
    }
    var pick = null;
    for (var i = 0; i < state.albums.length; i++) {
      var cand = state.albums[i];
      if (cand.cover_track_id) { pick = cand; break; }
    }
    if (!pick) { pick = state.albums[0]; }
    var tracks = state.tracks.filter(function (t) { return t.album_id === pick.id; });
    if (!tracks.length) { box.hidden = true; return; }
    box.hidden = false;
    renderArt($('spotlight-art'), pick.cover_track_id, pick.title, false);
    var bg = $('spotlight-bg');
    if (bg) {
      if (pick.cover_track_id) { bg.src = coverUrl(pick.cover_track_id, 360); bg.hidden = false; }
      else { bg.removeAttribute('src'); bg.hidden = true; }
    }
    $('spotlight-title').textContent = pick.title;
    var totalDur = tracks.reduce(function (acc, t) { return acc + (Number(t.duration) || 0); }, 0);
    var mins = totalDur > 0 ? (' \u00b7 ' + Math.max(1, Math.round(totalDur / 60)) + ' min') : '';
    $('spotlight-sub').textContent = pick.artist + (pick.year ? ' \u00b7 ' + pick.year : '') +
      ' \u00b7 ' + tracks.length + (tracks.length === 1 ? ' track' : ' tracks') + mins;
    var badge = $('spotlight-badge');
    var firstBadge = tracks[0] && tracks[0].quality_badge;
    if (badge) {
      if (firstBadge) { badge.textContent = firstBadge; badge.hidden = false; }
      else { badge.hidden = true; }
    }
    $('spotlight-play').onclick = function () { startQueue(tracks, 0, false); };
    $('spotlight-shuffle').onclick = function () { startQueue(tracks, 0, true); };
    $('spotlight-queue').onclick = function () { appendToQueue(tracks, pick.title); };
  }

  var TRACK_CHUNK_SIZE = 120;
  var tracksObserver = null;

  function renderHomeRails() {
    var hideRails = !!(state.query || !state.tracks.length);

    var albSec = $('home-albums-sec');
    var albGrid = $('home-albums-grid');
    if (albSec && albGrid) {
      clear(albGrid);
      var albums = state.albums.slice(0, 5);
      albSec.hidden = hideRails || !albums.length;
      if ($('home-albums-more')) { $('home-albums-more').textContent = 'View all ' + state.albums.length; }
      if (!albSec.hidden) { albums.forEach(function (alb) { albGrid.appendChild(buildAlbumCard(alb)); }); }
    }

    var plSec = $('home-playlists-sec');
    var plGrid = $('home-playlists-grid');
    if (plSec && plGrid) {
      clear(plGrid);
      plSec.hidden = hideRails;
      if (!plSec.hidden) {
        state.playlists.slice(0, 4).forEach(function (pl) { plGrid.appendChild(buildPlaylistCard(pl)); });
        var addCard = document.createElement('button');
        addCard.type = 'button';
        addCard.className = 'music-card music-card-new-pl';
        addCard.setAttribute('role', 'listitem');
        var plus = document.createElement('span');
        plus.className = 'new-pl-icon';
        plus.setAttribute('aria-hidden', 'true');
        plus.textContent = '+';
        var lbl = document.createElement('span');
        lbl.className = 'card-title';
        lbl.textContent = '+ New playlist';
        addCard.appendChild(plus);
        addCard.appendChild(lbl);
        addCard.addEventListener('click', function () {
          setTab('playlists');
          if ($('playlist-new-name')) { $('playlist-new-name').focus(); }
        });
        plGrid.appendChild(addCard);
      }
    }

    var artSec = $('home-artists-sec');
    var artGrid = $('home-artists-grid');
    if (artSec && artGrid) {
      clear(artGrid);
      var artists = state.artists.slice(0, 6);
      artSec.hidden = hideRails || !artists.length;
      if ($('home-artists-more')) { $('home-artists-more').textContent = 'All ' + state.artists.length + ' artists'; }
      if (!artSec.hidden) { artists.forEach(function (artist) { artGrid.appendChild(buildArtistCard(artist, true)); }); }
    }
  }

  function filteredSortedTracks() {
    var items = state.tracks.filter(function (t) {
      if (!matchesFormatFilter(t)) { return false; }
      return matchesQuery(t.title) || matchesQuery(t.artist) || matchesQuery(t.album);
    }).slice();
    if (state.formatFilter === 'recent') {
      items.sort(function (a, b) { return (b.mtime || 0) - (a.mtime || 0); });
    } else {
      items.sort(function (a, b) {
        return String(a.title || '').localeCompare(String(b.title || ''), undefined, { sensitivity: 'base' });
      });
    }
    return items;
  }

  function renderSongs() {
    var list = $('songs-list');
    if (!list) { return; }
    if (tracksObserver) { tracksObserver.disconnect(); tracksObserver = null; }
    clear(list);
    var items = filteredSortedTracks();
    if ($('songs-total-count')) {
      $('songs-total-count').textContent = items.length + (items.length === 1 ? ' song' : ' songs');
    }
    var rendered = 0;
    var sentinel = null;
    function appendMore() {
      if (rendered >= items.length) { return; }
      var end = Math.min(items.length, rendered + TRACK_CHUNK_SIZE);
      var frag = document.createDocumentFragment();
      for (var i = rendered; i < end; i++) {
        frag.appendChild(buildTrackRow(items[i], i, items));
      }
      rendered = end;
      if (sentinel && sentinel.parentNode === list) {
        list.insertBefore(frag, sentinel);
      } else {
        list.appendChild(frag);
      }
      if (rendered >= items.length && sentinel && sentinel.parentNode) {
        sentinel.parentNode.removeChild(sentinel);
        sentinel = null;
        if (tracksObserver) { tracksObserver.disconnect(); tracksObserver = null; }
      }
    }
    if (items.length > TRACK_CHUNK_SIZE) {
      sentinel = document.createElement('button');
      sentinel.type = 'button';
      sentinel.className = 'music-btn grid-sentinel';
      sentinel.textContent = 'Show more tracks';
      sentinel.addEventListener('click', appendMore);
      list.appendChild(sentinel);
      appendMore();
      if (window.IntersectionObserver && sentinel) {
        tracksObserver = new IntersectionObserver(function (entries) {
          for (var j = 0; j < entries.length; j++) {
            if (entries[j].isIntersecting) { appendMore(); break; }
          }
        }, { rootMargin: '400px 0px' });
        tracksObserver.observe(sentinel);
      }
    } else {
      appendMore();
    }
  }

  function renderTracks() {
    renderSpotlight();
    var list = $('tracks-list');
    clear(list);
    var items = filteredSortedTracks();
    if ($('quick-tracks-count')) {
      $('quick-tracks-count').textContent = 'All ' + items.length + (items.length === 1 ? ' song' : ' songs');
    }
    var quick = state.query ? items.slice(0, 12) : items.slice(0, 4);
    var frag = document.createDocumentFragment();
    quick.forEach(function (t, i) { frag.appendChild(buildTrackRow(t, i, items)); });
    list.appendChild(frag);
    renderHomeRails();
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
    if ($('detail-bg-img')) {
      if (album.cover_track_id) {
        $('detail-bg-img').src = coverUrl(album.cover_track_id, 360);
        $('detail-bg-img').hidden = false;
      } else {
        $('detail-bg-img').removeAttribute('src');
        $('detail-bg-img').hidden = true;
      }
    }
    $('detail-title').textContent = album.title;
    $('detail-sub').textContent = album.artist + (album.year ? ' \u00b7 ' + album.year : '') +
      ' \u00b7 ' + tracks.length + (tracks.length === 1 ? ' track' : ' tracks');
    var list = $('detail-tracks');
    clear(list);
    tracks.forEach(function (t, idx) { list.appendChild(buildTrackRow(t, idx, tracks, { hideThumb: true })); });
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

  function renderPlaylistArt(container, trackIds, fallbackName) {
    var coverIds = [];
    var seenAlbums = {};
    for (var i = 0; i < (trackIds || []).length && coverIds.length < 4; i++) {
      var tr = findTrackById(trackIds[i]);
      if (tr && tr.has_cover && !seenAlbums[tr.album_id || tr.id]) {
        seenAlbums[tr.album_id || tr.id] = true;
        coverIds.push(tr.id);
      }
    }
    if (coverIds.length >= 4) {
      clear(container);
      container.classList.add('is-mosaic');
      coverIds.forEach(function (cid) {
        var img = document.createElement('img');
        img.src = coverUrl(cid, 180);
        img.alt = '';
        img.loading = 'lazy';
        container.appendChild(img);
      });
      return;
    }
    container.classList.remove('is-mosaic');
    renderArt(container, coverIds[0] || '', fallbackName, false);
  }

  function renderPlaylists() {
    var grid = $('playlists-grid');
    clear(grid);
    var items = state.playlists.filter(function (pl) { return matchesQuery(pl.name); });
    $('playlists-empty').hidden = items.length > 0;
    items.forEach(function (pl) { grid.appendChild(buildPlaylistCard(pl)); });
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
    state.lyrics.activeIdx = -1;
    highlightActiveLyric(effectiveCurrentTime());
  }

  function highlightActiveLyric(currentTime) {
    if (!state.lyrics.synced) { return; }
    var drawerOpen = $('lyrics-drawer') && !$('lyrics-drawer').hidden;
    var npOpen = $('np-overlay') && !$('np-overlay').hidden;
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
        if (changed && j === activeIdx && container.clientHeight > 0) {
          var targetTop = nodes[j].offsetTop - (container.clientHeight / 2) + (nodes[j].offsetHeight / 2);
          try { container.scrollTo({ top: Math.max(0, targetTop), behavior: 'smooth' }); } catch (e) {
            container.scrollTop = Math.max(0, targetTop);
          }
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
    if (state.tab === 'songs') { renderSongs(); }
    else if (state.tab === 'albums') { renderAlbums(); }
    else if (state.tab === 'artists') { renderArtists(); }
    else if (state.tab === 'playlists') { renderPlaylists(); }
    else { renderTracks(); }
  }

  function makeDragHandleSvg() {
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('width', '16');
    svg.setAttribute('height', '16');
    svg.setAttribute('fill', 'currentColor');
    svg.setAttribute('aria-hidden', 'true');
    var pts = [[9, 6], [15, 6], [9, 12], [15, 12], [9, 18], [15, 18]];
    for (var p = 0; p < pts.length; p++) {
      var c = document.createElementNS(ns, 'circle');
      c.setAttribute('cx', String(pts[p][0]));
      c.setAttribute('cy', String(pts[p][1]));
      c.setAttribute('r', '1.6');
      svg.appendChild(c);
    }
    return svg;
  }

  function moveQueueItem(fromIdx, toIdx, focusHandleIndex) {
    if (fromIdx === toIdx || fromIdx < 0 || toIdx < 0 || fromIdx >= state.queue.length || toIdx >= state.queue.length) {
      return;
    }
    var item = state.queue.splice(fromIdx, 1)[0];
    state.queue.splice(toIdx, 0, item);
    if (state.queueIndex === fromIdx) {
      state.queueIndex = toIdx;
    } else if (fromIdx < state.queueIndex && toIdx >= state.queueIndex) {
      state.queueIndex -= 1;
    } else if (fromIdx > state.queueIndex && toIdx <= state.queueIndex) {
      state.queueIndex += 1;
    }
    renderQueue();
    scheduleSaveState();
    if (typeof focusHandleIndex === 'number') {
      var targetList = $('np-queue-list');
      if (targetList) {
        var handles = targetList.querySelectorAll('.queue-drag-handle');
        if (handles[focusHandleIndex]) { handles[focusHandleIndex].focus(); }
      }
    }
  }

  function wireQueueDrag(handle, wrap, list, idx) {
    var dragging = false;
    var startY = 0;
    var startScrollTop = 0;
    var lastClientY = 0;
    var dropIdx = idx;
    var rowStep = 0;
    var scrollRaf = 0;
    var baseMids = [];
    var allRows = [];

    function clearVisuals() {
      for (var r = 0; r < allRows.length; r++) {
        allRows[r].classList.remove('is-drop-before', 'is-drop-after', 'is-shifting', 'is-dragging');
        allRows[r].style.transform = '';
      }
      wrap.classList.remove('is-dragging');
      wrap.style.transform = '';
    }

    function updateDropTarget() {
      var listRect = list.getBoundingClientRect();
      var dy = (lastClientY - startY) + (list.scrollTop - startScrollTop);
      wrap.style.transform = 'translate3d(0,' + dy + 'px,0) scale(1.01)';

      var pointerInList = (lastClientY - listRect.top) + list.scrollTop;
      var target = idx;
      for (var r = 0; r < allRows.length; r++) {
        if (r === idx) { continue; }
        if (pointerInList < baseMids[r]) {
          target = r > idx ? r - 1 : r;
          break;
        }
        target = r > idx ? r : r + 1;
      }
      target = Math.max(0, Math.min(allRows.length - 1, target));
      dropIdx = target;

      for (var j = 0; j < allRows.length; j++) {
        if (j === idx) { continue; }
        var rowEl = allRows[j];
        var shift = 0;
        if (target > idx && j > idx && j <= target) { shift = -rowStep; }
        else if (target < idx && j >= target && j < idx) { shift = rowStep; }
        rowEl.style.transform = shift ? ('translate3d(0,' + shift + 'px,0)') : '';
        rowEl.classList.remove('is-drop-before', 'is-drop-after');
      }
    }

    function autoScrollTick() {
      scrollRaf = 0;
      if (!dragging) { return; }
      var rect = list.getBoundingClientRect();
      var edge = 48;
      var delta = 0;
      if (lastClientY < rect.top + edge) {
        delta = -Math.ceil(10 * (1 - Math.max(0, lastClientY - rect.top) / edge));
      } else if (lastClientY > rect.bottom - edge) {
        delta = Math.ceil(10 * (1 - Math.max(0, rect.bottom - lastClientY) / edge));
      }
      if (delta !== 0) {
        var prev = list.scrollTop;
        list.scrollTop = Math.max(0, Math.min(list.scrollHeight - list.clientHeight, prev + delta));
        if (list.scrollTop !== prev) {
          updateDropTarget();
        }
      }
      scrollRaf = requestAnimationFrame(autoScrollTick);
    }

    handle.addEventListener('keydown', function (ev) {
      if (ev.key === 'ArrowUp' && idx > 0) {
        ev.preventDefault();
        moveQueueItem(idx, idx - 1, idx - 1);
      } else if (ev.key === 'ArrowDown' && idx < state.queue.length - 1) {
        ev.preventDefault();
        moveQueueItem(idx, idx + 1, idx + 1);
      }
    });

    handle.addEventListener('pointerdown', function (ev) {
      if (ev.button !== 0 && ev.pointerType === 'mouse') { return; }
      ev.preventDefault();
      ev.stopPropagation();
      dragging = true;
      startY = ev.clientY;
      lastClientY = ev.clientY;
      startScrollTop = list.scrollTop;
      dropIdx = idx;
      allRows = Array.prototype.slice.call(list.querySelectorAll('.queue-row-wrap'));
      var startListRect = list.getBoundingClientRect();
      baseMids = allRows.map(function (el) {
        var r = el.getBoundingClientRect();
        return (r.top - startListRect.top) + startScrollTop + (r.height / 2);
      });
      var wrapRect = wrap.getBoundingClientRect();
      rowStep = Math.round(wrapRect.height + 2);
      for (var r = 0; r < allRows.length; r++) {
        if (r !== idx) { allRows[r].classList.add('is-shifting'); }
      }
      wrap.classList.add('is-dragging');
      if (handle.setPointerCapture) {
        try { handle.setPointerCapture(ev.pointerId); } catch (e) {}
      }
      if (!scrollRaf) { scrollRaf = requestAnimationFrame(autoScrollTick); }
    });

    handle.addEventListener('pointermove', function (ev) {
      if (!dragging) { return; }
      lastClientY = ev.clientY;
      updateDropTarget();
    });

    function finish(ev) {
      if (!dragging) { return; }
      dragging = false;
      if (scrollRaf) { cancelAnimationFrame(scrollRaf); scrollRaf = 0; }
      clearVisuals();
      if (handle.releasePointerCapture && ev && ev.pointerId != null) {
        try { handle.releasePointerCapture(ev.pointerId); } catch (e) {}
      }
      if (dropIdx !== idx) {
        moveQueueItem(idx, dropIdx);
      }
    }
    handle.addEventListener('pointerup', finish);
    handle.addEventListener('pointercancel', finish);
  }

  function renderQueueInto(list) {
    if (!list) { return; }
    clear(list);
    var aEl = activeAudio();
    state.queue.forEach(function (t, i) {
      var wrap = document.createElement('div');
      var isCur = i === state.queueIndex;
      wrap.className = 'queue-row-wrap' + (isCur ? ' is-playing' : '');
      wrap.setAttribute('role', 'listitem');

      var handle = document.createElement('button');
      handle.type = 'button';
      handle.className = 'queue-drag-handle';
      handle.setAttribute('aria-label', 'Reorder ' + t.title);
      handle.title = 'Drag to reorder';
      handle.appendChild(makeDragHandleSvg());
      wireQueueDrag(handle, wrap, list, i);
      wrap.appendChild(handle);

      var row = document.createElement('button');
      row.type = 'button';
      row.className = 'track-row';
      if (isCur) {
        var eqWrap = document.createElement('span');
        eqWrap.className = 'track-num';
        eqWrap.appendChild(makeEqNode(!aEl || aEl.paused));
        row.appendChild(eqWrap);
      }
      var thumb = document.createElement('span');
      thumb.className = 'track-thumb';
      thumb.setAttribute('aria-hidden', 'true');
      if (t.has_cover) {
        var timg = document.createElement('img');
        timg.src = coverUrl(t.id, 96);
        timg.alt = '';
        timg.loading = 'lazy';
        thumb.appendChild(timg);
      } else {
        thumb.appendChild(document.createTextNode((t.title || '?').charAt(0).toUpperCase()));
      }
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
      row.appendChild(thumb);
      row.appendChild(info);
      row.appendChild(dur);
      row.addEventListener('click', function () { playAt(i); });
      wrap.appendChild(row);
      if (!isCur) {
        var rm = document.createElement('button');
        rm.type = 'button';
        rm.className = 'queue-remove-btn';
        rm.setAttribute('aria-label', 'Remove from queue');
        rm.title = 'Remove';
        rm.appendChild(document.createTextNode('\u00d7'));
        rm.addEventListener('click', function () { removeFromQueue(i); });
        wrap.appendChild(rm);
      }
      list.appendChild(wrap);
    });
  }

  var QUEUE_STORAGE_KEY = 'lj_music_queue_v1';
  var restoringQueue = false;

  function saveLocalQueue() {
    if (restoringQueue) { return; }
    try {
      var ids = state.queue.slice(0, 500).map(function (t) { return t.id; });
      localStorage.setItem(QUEUE_STORAGE_KEY, JSON.stringify({
        ids: ids,
        index: state.queueIndex,
        uid: state.userId || ''
      }));
    } catch (e) {}
  }

  function loadLocalQueue(lastTrackId) {
    try {
      var raw = localStorage.getItem(QUEUE_STORAGE_KEY);
      if (!raw) { return null; }
      var parsed = JSON.parse(raw);
      if (!parsed || !Array.isArray(parsed.ids) || !parsed.ids.length) { return null; }
      if (state.userId && parsed.uid && String(parsed.uid) !== String(state.userId)) {
        return null;
      }
      var tracks = [];
      for (var i = 0; i < parsed.ids.length; i++) {
        var tr = findTrackById(parsed.ids[i]);
        if (tr) { tracks.push(tr); }
      }
      if (!tracks.length) { return null; }
      var idx = typeof parsed.index === 'number' ? Math.max(0, Math.min(tracks.length - 1, parsed.index)) : 0;
      if (lastTrackId) {
        for (var j = 0; j < tracks.length; j++) {
          if (tracks[j].id === lastTrackId) { idx = j; break; }
        }
      }
      return { tracks: tracks, index: idx };
    } catch (e) {
      return null;
    }
  }

  function renderQueue() {
    renderQueueInto($('queue-list'));
    renderQueueInto($('np-queue-list'));
    if ($('np-queue-meta')) {
      var totalSec = state.queue.reduce(function (acc, t) { return acc + (Number(t.duration) || 0); }, 0);
      var mins = totalSec > 0 ? (' \u00b7 ' + Math.max(1, Math.round(totalSec / 60)) + ' min') : '';
      $('np-queue-meta').textContent = state.queue.length + (state.queue.length === 1 ? ' track' : ' tracks') + mins;
    }
    saveLocalQueue();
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

  function findLikedPlaylist() {
    for (var i = 0; i < state.playlists.length; i++) {
      if (String(state.playlists[i].name || '').trim().toLowerCase() === 'liked') {
        return state.playlists[i];
      }
    }
    return null;
  }

  function syncLikeButton(track) {
    var pl = findLikedPlaylist();
    var liked = !!(track && pl && pl.track_ids && pl.track_ids.indexOf(track.id) !== -1);
    ['np-like', 'mp-like'].forEach(function (id) {
      var btn = $(id);
      if (!btn) { return; }
      btn.setAttribute('aria-pressed', liked ? 'true' : 'false');
      btn.title = liked ? 'Remove from Liked' : 'Add to Liked';
    });
  }

  function toggleLikeCurrent() {
    var cur = state.queue[state.queueIndex];
    if (!cur) { return; }
    var pl = findLikedPlaylist();
    if (!pl) {
      apiPost('/api/music/playlists', { action: 'create', name: 'Liked' }).then(function (res) {
        if (!res.ok || !res.data || !res.data.playlist) { return; }
        var created = res.data.playlist;
        apiPost('/api/music/playlists/items', { action: 'add', playlist_id: created.id, track_id: cur.id }).then(function () {
          loadPlaylists().then(function () { syncLikeButton(cur); showToast('Added to Liked'); });
        });
      });
      return;
    }
    var liked = pl.track_ids && pl.track_ids.indexOf(cur.id) !== -1;
    apiPost('/api/music/playlists/items', {
      action: liked ? 'remove' : 'add',
      playlist_id: pl.id,
      track_id: cur.id
    }).then(function () {
      loadPlaylists().then(function () {
        syncLikeButton(cur);
        showToast(liked ? 'Removed from Liked' : 'Added to Liked');
      });
    });
  }

  function syncNowPlayingMeta(track) {
    if (!track) { return; }
    $('mp-title').textContent = track.title;
    $('mp-artist').textContent = track.artist + ' \u00b7 ' + track.album;
    if ($('mp-badge')) {
      var shortFmt = track.lossless ? 'FLAC' : (track.quality_badge ? track.quality_badge.split(' ').pop() : '');
      if (shortFmt) { $('mp-badge').textContent = shortFmt; $('mp-badge').hidden = false; }
      else { $('mp-badge').hidden = true; }
    }
    renderArt($('mp-cover'), track.has_cover ? track.id : '', track.title, false);
    if ($('np-title')) { $('np-title').textContent = track.title; }
    if ($('np-artist')) { $('np-artist').textContent = track.artist + ' \u00b7 ' + track.album; }
    syncLikeButton(track);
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
    ensureWebAudio();
    audio.muted = state.muted;
    setElementGain(audio, targetVolumeFor(track));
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
    var a = activeAudio();
    if (a) { setElementGain(a, targetVolumeFor(state.queue[state.queueIndex])); }
    $('mp-mute').setAttribute('aria-pressed', state.muted ? 'true' : 'false');
    if ($('np-mute')) { $('np-mute').setAttribute('aria-pressed', state.muted ? 'true' : 'false'); }
  }

  function setVolume(val) {
    var vol = Math.max(0, Math.min(1, Number(val)));
    state.volume = vol;
    state.muted = vol === 0;
    var audio = activeAudio();
    if (audio) {
      setElementGain(audio, targetVolumeFor(state.queue[state.queueIndex]));
      audio.muted = state.muted;
    }
    if ($('music-audio-b') && $('music-audio-b') !== audio) {
      $('music-audio-b').muted = state.muted;
    }
    if ($('music-audio') && $('music-audio') !== audio) {
      $('music-audio').muted = state.muted;
    }
    $('mp-volume').value = String(vol);
    if ($('mp-vol-pct')) { $('mp-vol-pct').textContent = Math.round(vol * 100) + '%'; }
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
    function syncCrossfadeChips() {
      var val = String(getCrossfadeSec());
      var grp = $('np-crossfade-group');
      if (!grp) { return; }
      grp.querySelectorAll('button[data-cf]').forEach(function (b) {
        var on = b.getAttribute('data-cf') === val;
        b.classList.toggle('is-active', on);
        b.setAttribute('aria-checked', on ? 'true' : 'false');
      });
    }
    function syncReplayGainChips() {
      var val = getRgMode();
      var grp = $('np-replaygain-group');
      if (!grp) { return; }
      grp.querySelectorAll('button[data-rg]').forEach(function (b) {
        var on = b.getAttribute('data-rg') === val;
        b.classList.toggle('is-active', on);
        b.setAttribute('aria-checked', on ? 'true' : 'false');
      });
    }
    var cfGrp = $('np-crossfade-group');
    if (cfGrp) {
      syncCrossfadeChips();
      cfGrp.addEventListener('click', function (ev) {
        var btn = ev.target.closest ? ev.target.closest('button[data-cf]') : null;
        if (!btn) { return; }
        try { localStorage.setItem(CROSSFADE_KEY, btn.getAttribute('data-cf')); } catch (e) {}
        syncCrossfadeChips();
        showToast('Crossfade: ' + btn.textContent);
      });
    }
    var rgGrp = $('np-replaygain-group');
    if (rgGrp) {
      syncReplayGainChips();
      rgGrp.addEventListener('click', function (ev) {
        var btn = ev.target.closest ? ev.target.closest('button[data-rg]') : null;
        if (!btn) { return; }
        try { localStorage.setItem(RG_KEY, btn.getAttribute('data-rg')); } catch (e) {}
        syncReplayGainChips();
        var curEl = activeAudio();
        if (curEl) { setElementGain(curEl, targetVolumeFor(state.queue[state.queueIndex])); }
        showToast('Normalize: ' + btn.textContent);
      });
    }
    var vizBtn = $('np-viz-toggle');
    if (vizBtn) {
      var vizOn = isVizEnabled();
      vizBtn.classList.toggle('is-active', vizOn);
      vizBtn.setAttribute('aria-pressed', vizOn ? 'true' : 'false');
      vizBtn.textContent = vizOn ? 'On' : 'Off';
      vizBtn.addEventListener('click', function () {
        var next = !isVizEnabled();
        try { localStorage.setItem(VIZ_KEY, next ? '1' : '0'); } catch (e) {}
        vizBtn.classList.toggle('is-active', next);
        vizBtn.setAttribute('aria-pressed', next ? 'true' : 'false');
        vizBtn.textContent = next ? 'On' : 'Off';
        if ($('np-viz')) { $('np-viz').hidden = !next; }
        if (next) { startVizLoop(); } else { stopVizLoop(); }
      });
    }
    if ($('np-settings-pop')) {
      $('np-settings-pop').addEventListener('click', function (ev) { ev.stopPropagation(); });
    }
    if ($('np-like')) { $('np-like').addEventListener('click', toggleLikeCurrent); }
    if ($('mp-like')) { $('mp-like').addEventListener('click', toggleLikeCurrent); }
    if ($('quick-tracks-count')) { $('quick-tracks-count').addEventListener('click', function () { setTab('songs'); }); }
    if ($('home-albums-more')) { $('home-albums-more').addEventListener('click', function () { setTab('albums'); }); }
    if ($('home-playlists-more')) { $('home-playlists-more').addEventListener('click', function () { setTab('playlists'); }); }
    if ($('home-artists-more')) { $('home-artists-more').addEventListener('click', function () { setTab('artists'); }); }
    var filterBar = $('music-filters');
    if (filterBar) {
      filterBar.addEventListener('click', function (ev) {
        var chip = ev.target.closest ? ev.target.closest('.music-filter-chip') : null;
        if (!chip) { return; }
        state.formatFilter = chip.getAttribute('data-mfilter') || 'all';
        var chips = filterBar.querySelectorAll('.music-filter-chip');
        for (var i = 0; i < chips.length; i++) {
          var on = chips[i] === chip;
          chips[i].classList.toggle('is-active', on);
          chips[i].setAttribute('aria-pressed', on ? 'true' : 'false');
        }
        renderCurrent();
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
    if ($('mini-player')) {
      $('mini-player').addEventListener('click', function (ev) {
        if (ev.target.closest && ev.target.closest('button, input, a, select, .mp-vol-pop, .mp-top-seek')) { return; }
        openNowPlaying();
      });
    }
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
    if ($('np-mob-lyrics')) {
      $('np-mob-lyrics').addEventListener('click', function () {
        var cur = $('np-overlay') && $('np-overlay').dataset.mobileView;
        setMobileNowPlayingView(cur === 'lyrics' ? 'player' : 'lyrics');
      });
    }
    if ($('np-mob-queue')) {
      $('np-mob-queue').addEventListener('click', function () {
        var cur = $('np-overlay') && $('np-overlay').dataset.mobileView;
        setMobileNowPlayingView(cur === 'queue' ? 'player' : 'queue');
      });
    }
    document.querySelectorAll('[data-np-back]').forEach(function (btn) {
      btn.addEventListener('click', function () { setMobileNowPlayingView('player'); });
    });
    if ($('np-add-playlist')) {
      $('np-add-playlist').addEventListener('click', function () {
        var cur = state.queue[state.queueIndex];
        if (cur) { openPlaylistPicker(cur.id); }
      });
    }
    if ($('np-settings-btn') && $('np-settings-pop')) {
      $('np-settings-btn').addEventListener('click', function (ev) {
        ev.stopPropagation();
        var pop = $('np-settings-pop');
        pop.hidden = !pop.hidden;
        this.setAttribute('aria-expanded', pop.hidden ? 'false' : 'true');
      });
      document.addEventListener('click', function (ev) {
        var pop = $('np-settings-pop');
        var btn = $('np-settings-btn');
        if (!pop || pop.hidden) { return; }
        if (!pop.contains(ev.target) && ev.target !== btn && (!btn || !btn.contains(ev.target))) {
          pop.hidden = true;
          if (btn) { btn.setAttribute('aria-expanded', 'false'); }
        }
      });
    }
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && $('np-settings-pop') && !$('np-settings-pop').hidden) {
        $('np-settings-pop').hidden = true;
        if ($('np-settings-btn')) { $('np-settings-btn').setAttribute('aria-expanded', 'false'); }
        return;
      }
      if (e.key === 'Escape' && $('np-overlay') && !$('np-overlay').hidden && $('pl-picker').hidden) {
        var mobView = $('np-overlay').dataset.mobileView;
        if (window.innerWidth <= 820 && (mobView === 'lyrics' || mobView === 'queue')) {
          setMobileNowPlayingView('player');
          return;
        }
        closeNowPlaying();
        return;
      }
      var activeEl = document.activeElement;
      var tag = (activeEl && activeEl.tagName || '').toUpperCase();
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') { return; }
      if (!state.queue.length || state.queueIndex < 0) { return; }
      var npOpen = $('np-overlay') && !$('np-overlay').hidden;
      var onDragHandle = activeEl && activeEl.classList && activeEl.classList.contains('queue-drag-handle');
      if (e.key === ' ') {
        if (tag === 'BUTTON' || tag === 'A') { return; }
        e.preventDefault();
        togglePlayPause();
      } else if (e.key === 'ArrowRight') {
        if (npOpen || (tag !== 'BUTTON' && tag !== 'A')) {
          e.preventDefault();
          seekTo(effectiveCurrentTime() + 10);
          showToast('+10s');
        }
      } else if (e.key === 'ArrowLeft') {
        if (npOpen || (tag !== 'BUTTON' && tag !== 'A')) {
          e.preventDefault();
          seekTo(effectiveCurrentTime() - 10);
          showToast('-10s');
        }
      } else if (e.key === 'ArrowUp' && !onDragHandle && npOpen) {
        e.preventDefault();
        setVolume(Math.min(1, Math.round((state.volume + 0.05) * 100) / 100));
        showToast('Volume ' + Math.round(state.volume * 100) + '%');
      } else if (e.key === 'ArrowDown' && !onDragHandle && npOpen) {
        e.preventDefault();
        setVolume(Math.max(0, Math.round((state.volume - 0.05) * 100) / 100));
        showToast('Volume ' + Math.round(state.volume * 100) + '%');
      } else if ((e.key === 'm' || e.key === 'M') && npOpen) {
        e.preventDefault();
        toggleMute();
        showToast(state.muted ? 'Muted' : ('Volume ' + Math.round(state.volume * 100) + '%'));
      }
    });
    if ($('mp-lyrics-btn')) {
      $('mp-lyrics-btn').addEventListener('click', function () {
        var drawer = $('lyrics-drawer');
        drawer.hidden = !drawer.hidden;
        if (!drawer.hidden) { $('queue-drawer').hidden = true; if ($('mp-queue-btn')) { $('mp-queue-btn').setAttribute('aria-expanded', 'false'); } renderLyrics(); }
        this.setAttribute('aria-expanded', drawer.hidden ? 'false' : 'true');
      });
    }
    if ($('lyrics-close')) {
      $('lyrics-close').addEventListener('click', function () {
        $('lyrics-drawer').hidden = true;
        if ($('mp-lyrics-btn')) { $('mp-lyrics-btn').setAttribute('aria-expanded', 'false'); }
      });
    }
    if ($('mp-queue-btn')) {
      $('mp-queue-btn').addEventListener('click', function () {
        var drawer = $('queue-drawer');
        drawer.hidden = !drawer.hidden;
        if (!drawer.hidden) { $('lyrics-drawer').hidden = true; if ($('mp-lyrics-btn')) { $('mp-lyrics-btn').setAttribute('aria-expanded', 'false'); } }
        this.setAttribute('aria-expanded', drawer.hidden ? 'false' : 'true');
      });
    }
    if ($('queue-close')) {
      $('queue-close').addEventListener('click', function () {
        $('queue-drawer').hidden = true;
        if ($('mp-queue-btn')) { $('mp-queue-btn').setAttribute('aria-expanded', 'false'); }
      });
    }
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
      el.addEventListener('play', function () {
        if (el === activeAudio()) {
          syncPlayButtons(true);
          startVizLoop();
          renderCurrent();
        }
      });
      el.addEventListener('pause', function () {
        if (el === activeAudio() && !crossfading) {
          syncPlayButtons(false);
          stopVizLoop();
          renderCurrent();
          scheduleSaveState();
        }
      });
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
        var restored = loadLocalQueue(st.last_track_id || '');
        if (restored) {
          restoringQueue = true;
          state.queue = restored.tracks;
          state.queueIndex = restored.index;
          state.wantPlay = false;
          state.seekOffset = 0;
          var curTrack = state.queue[state.queueIndex];
          $('mini-player').hidden = false;
          syncNowPlayingMeta(curTrack);
          syncTimeUi();
          renderQueue();
          loadLyrics(curTrack.id);
          restoringQueue = false;
        } else if (st.last_track_id) {
          var t = findTrackById(st.last_track_id);
          if (t) {
            restoringQueue = true;
            state.queue = [t];
            state.queueIndex = 0;
            state.wantPlay = false;
            state.seekOffset = 0;
            $('mini-player').hidden = false;
            syncNowPlayingMeta(t);
            syncTimeUi();
            renderQueue();
            loadLyrics(t.id);
            restoringQueue = false;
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
        var losslessCount = state.tracks.filter(function (t) { return !!t.lossless; }).length;
        $('music-counts').textContent =
          state.tracks.length + (state.tracks.length === 1 ? ' song' : ' songs') +
          ' \u00b7 ' + state.albums.length + (state.albums.length === 1 ? ' album' : ' albums') +
          ' \u00b7 ' + state.artists.length + (state.artists.length === 1 ? ' artist' : ' artists') +
          (losslessCount ? (' \u00b7 ' + losslessCount + ' lossless') : '');
        if ($('music-filters')) { $('music-filters').hidden = state.tracks.length === 0; }
        $('music-empty').hidden = state.tracks.length > 0;
        renderCurrent();
        loadPlaylists().then(function () { if (state.tab === 'tracks') { renderHomeRails(); } });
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
        var sh = shell();
        if (cfg && sh && sh.setServerFooter) { sh.setServerFooter(cfg.server_name || 'LiteJelly', cfg.version || ''); }
        syncGliders(true);
      })
      .catch(function () {});
    fetch('/api/auth/session', { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data && data.preferences) { applyTheme(data.preferences); }
        if (data && data.user) {
          state.userId = data.user.id || data.user.username || '';
          var name = data.user.display_name || data.user.username || '';
          $('music-who-name').textContent = name;
          $('music-who-avatar').textContent = (name || '?').charAt(0).toUpperCase();
          $('music-who').hidden = false;
          if (window.LiteJelly && window.LiteJelly.shell && window.LiteJelly.shell.mountUserMenu) {
            window.LiteJelly.shell.mountUserMenu({ anchor: $('music-who'), user: data.user, isAdmin: !!data.is_admin });
          }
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
    var startX = null;
    var startY = null;
    var prevY = 0;
    var prevT = 0;
    var vy = 0;
    var dy = 0;
    var dragging = false;
    var activeHandle = null;

    function attach(handle) {
      if (!handle) { return; }
      handle.addEventListener('pointerdown', function (e) {
        if (npTransition) { return; }
        if (e.button && e.button !== 0) { return; }
        if (e.target && e.target.closest && e.target.closest('button, input, a, .np-settings-pop')) { return; }
        startX = e.clientX;
        startY = e.clientY;
        prevY = e.clientY;
        prevT = performance.now();
        vy = 0;
        dy = 0;
        dragging = false;
        activeHandle = handle;
      });
      handle.addEventListener('pointermove', function (e) {
        if (startY === null || activeHandle !== handle) { return; }
        var curDx = e.clientX - startX;
        var curDy = e.clientY - startY;
        if (!dragging) {
          if (curDy < 6 || Math.abs(curDx) > Math.abs(curDy)) { return; }
          dragging = true;
          overlay.style.transition = 'none';
          if ($('np-cover')) { $('np-cover').style.transition = 'none'; }
          if (handle.setPointerCapture) { try { handle.setPointerCapture(e.pointerId); } catch (err) {} }
        }
        var now = performance.now();
        var dt = Math.max(8, now - prevT);
        vy = (e.clientY - prevY) / dt;
        prevY = e.clientY;
        prevT = now;
        dy = Math.max(0, curDy);
        overlay.style.transform = 'translate3d(0,' + dy.toFixed(1) + 'px,0)';
        overlay.style.opacity = String(Math.max(0.35, 1 - dy / 460));
        if ($('np-cover')) {
          var scale = 1 - Math.min(0.1, dy / 1600);
          $('np-cover').style.transform = 'scale(' + scale.toFixed(4) + ')';
        }
      });
      function finish() {
        if (startY === null || activeHandle !== handle) { return; }
        var shouldClose = dragging && (dy > 95 || (vy > 0.55 && dy > 28));
        var wasDragging = dragging;
        startX = null;
        startY = null;
        dragging = false;
        activeHandle = null;
        if (shouldClose) {
          closeNowPlaying();
          return;
        }
        if (wasDragging) {
          overlay.style.transition = '';
          overlay.style.transform = '';
          overlay.style.opacity = '';
          if ($('np-cover')) {
            $('np-cover').style.transition = 'transform var(--duration-normal) var(--ease-smooth-out)';
            $('np-cover').style.transform = '';
            setTimeout(function () { if ($('np-cover')) { $('np-cover').style.transition = ''; } }, 280);
          }
        }
        dy = 0;
      }
      handle.addEventListener('pointerup', finish);
      handle.addEventListener('pointercancel', finish);
    }

    attach(overlay.querySelector('.np-card-top'));
    attach($('np-cover'));
  }

  document.addEventListener('DOMContentLoaded', function () {
    initHeader();
    wireNowPlayingDrag();
    $('tab-albums').addEventListener('click', function () { setTab('albums'); });
    $('tab-artists').addEventListener('click', function () { setTab('artists'); });
    $('tab-tracks').addEventListener('click', function () { setTab('tracks'); });
    if ($('tab-songs')) { $('tab-songs').addEventListener('click', function () { setTab('songs'); }); }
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
