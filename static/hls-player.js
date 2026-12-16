/* On-demand HLS playback adapter (lazy-loaded on first non-Direct stream). */
(function () {
  'use strict';

  let hlsLibPromise = null;

  function ensureHlsLib() {
    if (window.Hls) return Promise.resolve(window.Hls);
    if (hlsLibPromise) return hlsLibPromise;
    hlsLibPromise = new Promise(resolve => {
      const script = document.createElement('script');
      script.src = '/static/vendor/hls.light.min.js';
      script.async = true;
      script.onload = () => resolve(window.Hls || null);
      script.onerror = () => resolve(null);
      document.head.appendChild(script);
    });
    return hlsLibPromise;
  }

  function hlsSessionUrl(plan, ss, anchor) {
    const base = plan.hls_url || '';
    const separator = base.indexOf('?') === -1 ? '?' : '&';
    return base + separator + 'ss=' + encodeURIComponent(ss) +
      '&anchor=' + encodeURIComponent(anchor.toFixed(3));
  }

  async function startHlsStream(ctx) {
    const plan = ctx.plan;
    const target = ctx.target;
    const initial = ctx.initial;
    const forward = ctx.forward;
    const operation = ctx.operation;
    const state = ctx.state;
    const video = ctx.video;
    const hls = ctx.hls;
    const metrics = ctx.metrics;

    if (!initial && ctx.hlsActive()) {
      const localTarget = Math.max(0, target - hls.anchor + metrics.timelineBias);
      if (localTarget >= 0 && (ctx.isBuffered(localTarget) ||
          (hls.maxLocalEnd > 0 && localTarget <= hls.maxLocalEnd + 2))) {
        video.currentTime = localTarget;
        return;
      }
    }

    const point = await ctx.resolveLanding(plan, target, forward, operation.signal);
    if (!ctx.session.current(operation) || state.playback !== plan) return;

    let sessData = null;
    const reqAt = Date.now();
    try {
      const resp = await fetch(hlsSessionUrl(plan, point.ss, point.landing), {
        cache: 'no-store',
        signal: operation.signal
      });
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      sessData = await resp.json();
      if (!sessData || !sessData.ok || !sessData.playlist_url) {
        throw new Error((sessData && sessData.error) || 'Invalid HLS session');
      }
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (!ctx.session.current(operation) || state.playback !== plan) return;
      ctx.fallbackFromHls(err ? err.message : 'HLS request failed', target);
      return;
    }
    if (!ctx.session.current(operation) || state.playback !== plan) return;
    metrics.streamTtfbMs = Date.now() - reqAt;

    let Hls = null;
    if (window.MediaSource) {
      Hls = await ensureHlsLib();
      if (!ctx.session.current(operation) || state.playback !== plan) return;
    }
    const useHlsJs = !!(Hls && Hls.isSupported && Hls.isSupported());
    if (!useHlsJs && !ctx.nativeHlsSupported()) {
      ctx.fallbackFromHls('HLS is not supported in this browser', target);
      return;
    }

    ctx.teardownHls();
    const serial = hls.serial;
    hls.plan = plan;
    hls.anchor = typeof sessData.anchor === 'number' ? sessData.anchor : point.landing;
    state.offset = hls.anchor;
    metrics.appliedOffset = hls.anchor;
    metrics.videoStartPts = typeof sessData.video_start_pts === 'number' ? sessData.video_start_pts : null;
    metrics.audioStartPts = typeof sessData.audio_start_pts === 'number' ? sessData.audio_start_pts : null;
    metrics.avDeltaMs = typeof sessData.av_delta_ms === 'number' ? sessData.av_delta_ms : null;
    metrics.timelineBias = metrics.videoStartPts !== null ? metrics.videoStartPts : 0;

    const startPos = Math.max(0, target - hls.anchor + metrics.timelineBias);

    if (useHlsJs) {
      const inst = new Hls({
        enableWorker: true,
        lowLatencyMode: false,
        maxBufferLength: 45,
        maxMaxBufferLength: 90,
        backBufferLength: 30,
        fragLoadingMaxRetry: 6,
        manifestLoadingMaxRetry: 4,
        levelLoadingMaxRetry: 4,
        startPosition: startPos > 0.25 ? startPos : -1
      });
      hls.instance = inst;
      let networkRetries = 0;

      inst.on(Hls.Events.LEVEL_UPDATED, (ev, data) => {
        if (serial !== hls.serial) return;
        const details = data && data.details;
        if (details && typeof details.totalduration === 'number') {
          hls.maxLocalEnd = Math.max(hls.maxLocalEnd, details.totalduration);
        }
      });
      inst.on(Hls.Events.FRAG_LOADED, (ev, data) => {
        if (serial !== hls.serial) return;
        const stats = data && data.frag && data.frag.stats;
        const bytes = stats ? (stats.total || stats.loaded || 0) : 0;
        ctx.recordChunkMetrics(bytes);
        if (data && data.frag && typeof data.frag.end === 'number') {
          hls.maxLocalEnd = Math.max(hls.maxLocalEnd, data.frag.end);
        }
        networkRetries = 0;
      });
      inst.on(Hls.Events.ERROR, (ev, data) => {
        if (serial !== hls.serial || !data || !data.fatal) return;
        if (data.type === Hls.ErrorTypes.NETWORK_ERROR && networkRetries < 2) {
          networkRetries++;
          metrics.reconnects++;
          metrics.lastReconnectAt = Date.now();
          inst.startLoad();
          return;
        }
        ctx.fallbackFromHls('HLS ' + (data.details || 'error'), ctx.displayTime());
      });

      inst.loadSource(sessData.playlist_url);
      inst.attachMedia(video);
      ctx.beginPlayback(video, operation, true);
    } else {
      hls.native = true;
      video.src = sessData.playlist_url;
      if (startPos > 0.25) {
        ctx.session.once(operation, video, 'loadedmetadata', () => {
          if (serial === hls.serial) video.currentTime = startPos;
        });
      }
      ctx.beginPlayback(video, operation, false);
    }
    if (initial) ctx.attachSubtitleTracks();
    if (ctx.onRealign) ctx.onRealign();
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.startHlsStream = startHlsStream;
})();
