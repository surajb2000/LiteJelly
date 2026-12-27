/* On-demand HLS playback adapter (lazy-loaded on first non-Direct stream). */
(function () {
  'use strict';

  let hlsLibPromise = null;

  function ensureHlsLib() {
    if (window.Hls) return Promise.resolve(window.Hls);
    if (hlsLibPromise) return hlsLibPromise;
    hlsLibPromise = new Promise(resolve => {
      const script = document.createElement('script');
      script.src = '/static/vendor/hls.min.js';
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

  const CODEC_ERROR_DETAILS = {
    bufferIncompatibleCodecsError: true,
    manifestIncompatibleCodecsError: true,
    bufferAppendingError: true,
    fragParsingError: true
  };

  function createHlsSourceAdapter(plan, ctx) {
    const isExternal = !!plan.ext_hls_vod;
    return {
      isExternal: isExternal,
      shouldExposeLevels: function () {
        return isExternal && typeof ctx.onHlsLevels === 'function';
      },
      seekLocal: function (target, hls, metrics, video) {
        if (isExternal) {
          video.currentTime = Math.max(0, target);
          return true;
        }
        const rawLocal = target - hls.anchor + metrics.timelineBias;
        const minStart = typeof hls.minLocalStart === 'number' ? hls.minLocalStart : 0;
        if (rawLocal >= -0.25 && rawLocal >= minStart - 0.25) {
          const localTarget = Math.max(0, rawLocal);
          if (ctx.isBuffered(localTarget) ||
              (hls.maxLocalEnd > 0 && localTarget <= hls.maxLocalEnd + 2)) {
            video.currentTime = localTarget;
            return true;
          }
        }
        return false;
      },
      openSession: async function (point, operation, hls) {
        if (isExternal) {
          return { ok: true, playlist_url: plan.hls_url, anchor: 0 };
        }
        const resp = await fetch(hlsSessionUrl(plan, point.ss, point.landing) + ctx.hlsRequestParams(), {
          credentials: 'same-origin',
          cache: 'no-store',
          signal: operation.signal
        });
        if (resp.status === 409) return { aborted: true };
        if (resp.status === 503 && (hls.busyRetries || 0) < 2) {
          hls.busyRetries = (hls.busyRetries || 0) + 1;
          if (ctx.showToast) ctx.showToast('Server busy, retrying stream\u2026', 2000);
          await new Promise(r => setTimeout(r, 1500));
          return { retry: true };
        }
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const sessData = await resp.json();
        if (!sessData || !sessData.ok || !sessData.playlist_url) {
          throw new Error((sessData && sessData.error) || 'Invalid HLS session');
        }
        // Reset retry budget after every healthy session response.
        hls.busyRetries = 0;
        return sessData;
      },
      handleHttpError: function (data, status, serial, hls) {
        if (!isExternal || !(status >= 400)) return false;
        if (typeof ctx.onTransition === 'function') ctx.onTransition('FAILED', 'ext HLS HTTP ' + status);
        if (ctx.showBuffering) ctx.showBuffering(false);
        const report = detail => {
          if (serial !== hls.serial) return;
          if (ctx.showToast) ctx.showToast('Stream failed: ' + detail, 8000);
        };
        const inlineBody = data.response && (data.response.text || data.response.data);
        if (typeof inlineBody === 'string' && inlineBody.trim()) {
          try {
            const parsed = JSON.parse(inlineBody);
            report((parsed && parsed.error) || ('HTTP ' + status));
            return true;
          } catch (err) { /* fall through */ }
        }
        const failedUrl = (data.context && data.context.url) || (data.frag && data.frag.url) || data.url || '';
        // hls.js drops error bodies, so ask the proxy once with a short timeout for its JSON reason.
        if (failedUrl && failedUrl.indexOf('/media/ext/') !== -1) {
          const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
          const timer = ctrl ? setTimeout(() => ctrl.abort(), 3000) : null;
          fetch(failedUrl, ctrl
            ? { credentials: 'same-origin', cache: 'no-store', signal: ctrl.signal }
            : { credentials: 'same-origin', cache: 'no-store' })
            .then(r => r.json())
            .then(j => report((j && j.error) || ('HTTP ' + status)))
            .catch(() => report('HTTP ' + status))
            .then(() => { if (timer) clearTimeout(timer); });
        } else {
          report('HTTP ' + status);
        }
        return true;
      }
    };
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
    const adapter = createHlsSourceAdapter(plan, ctx);
    const getResumeTime = typeof ctx.resumeTime === 'function'
      ? ctx.resumeTime
      : (typeof ctx.safeResumeTime === 'function' ? ctx.safeResumeTime : ctx.displayTime);

    if (!initial && !ctx.forceRestart && ctx.hlsActive()) {
      if (adapter.seekLocal(target, hls, metrics, video)) return;
    }

    const point = await ctx.resolveLanding(plan, target, forward, operation.signal);
    if (!ctx.session.current(operation) || state.playback !== plan) return;

    let sessData = null;
    const reqAt = Date.now();
    try {
      sessData = await adapter.openSession(point, operation, hls);
      if (sessData && sessData.aborted) return;
      if (sessData && sessData.retry) {
        if (!ctx.session.current(operation) || state.playback !== plan) return;
        return startHlsStream(ctx);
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
    hls.lastData = Date.now();
    hls.anchor = typeof sessData.anchor === 'number' ? sessData.anchor : point.landing;
    state.offset = hls.anchor;
    metrics.appliedOffset = hls.anchor;
    metrics.videoStartPts = typeof sessData.video_start_pts === 'number' ? sessData.video_start_pts : null;
    metrics.audioStartPts = typeof sessData.audio_start_pts === 'number' ? sessData.audio_start_pts : null;
    metrics.avDeltaMs = typeof sessData.av_delta_ms === 'number' ? sessData.av_delta_ms : null;
    metrics.timelineBias = metrics.videoStartPts !== null ? metrics.videoStartPts : 0;

    const startPos = Math.max(0, target - hls.anchor + metrics.timelineBias);

    let recoveryStarted = false;
    function recoverHls(resumeAt, reason) {
      if (recoveryStarted || serial !== hls.serial || !ctx.session.active || state.playback !== plan) return;
      recoveryStarted = true;
      const safeAt = (typeof resumeAt === 'number' && resumeAt > 0) ? resumeAt : Math.max(0, getResumeTime() || 0);
      if ((hls.sessionRecoveries || 0) >= 2) {
        ctx.fallbackFromHls(reason, safeAt);
        return;
      }
      hls.sessionRecoveries = (hls.sessionRecoveries || 0) + 1;
      metrics.reconnects++;
      metrics.lastReconnectAt = Date.now();
      if (typeof ctx.onTransition === 'function') ctx.onTransition('RECOVERING', reason || 'HLS recovery');
      if (ctx.showBuffering) ctx.showBuffering(true);
      const nextOp = ctx.session.next('source');
      startHlsStream({
        plan: plan,
        target: safeAt,
        initial: false,
        forward: false,
        forceRestart: true,
        operation: nextOp,
        state: state,
        session: ctx.session,
        video: video,
        hls: hls,
        metrics: metrics,
        hlsActive: ctx.hlsActive,
        isBuffered: ctx.isBuffered,
        nativeHlsSupported: ctx.nativeHlsSupported,
        teardownHls: ctx.teardownHls,
        hlsRequestParams: ctx.hlsRequestParams,
        fallbackFromHls: ctx.fallbackFromHls,
        recordChunkMetrics: ctx.recordChunkMetrics,
        resolveLanding: ctx.resolveLanding,
        beginPlayback: ctx.beginPlayback,
        attachSubtitleTracks: ctx.attachSubtitleTracks,
        showBuffering: ctx.showBuffering,
        showToast: ctx.showToast,
        displayTime: ctx.displayTime,
        safeResumeTime: getResumeTime,
        resumeTime: getResumeTime,
        onTransition: ctx.onTransition,
        onRealign: ctx.onRealign,
        onHlsLevels: ctx.onHlsLevels
      });
    }
    hls.recoverFn = recoverHls;

    if (useHlsJs) {
      const inst = new Hls({
        enableWorker: false,
        lowLatencyMode: false,
        maxBufferLength: 30,
        maxMaxBufferLength: 60,
        maxBufferSize: 120 * 1000 * 1000,
        backBufferLength: 30,
        maxBufferHole: 0.5,
        fragLoadingMaxRetry: 4,
        fragLoadingTimeOut: 20000,
        manifestLoadingMaxRetry: 3,
        manifestLoadingTimeOut: 15000,
        levelLoadingMaxRetry: 3,
        startPosition: startPos
      });
      hls.instance = inst;
      let networkRetries = 0;
      let mediaRetries = 0;
      let lastMediaRecover = 0;

      if (adapter.shouldExposeLevels()) {
        inst.on(Hls.Events.MANIFEST_PARSED, (ev, data) => {
          if (serial !== hls.serial) return;
          const rawLevels = (data && Array.isArray(data.levels)) ? data.levels : (inst.levels || []);
          const levels = [];
          for (let i = 0; i < rawLevels.length; i++) {
            const lv = rawLevels[i] || {};
            const h = typeof lv.height === 'number' ? lv.height : 0;
            const bw = typeof lv.bitrate === 'number' ? lv.bitrate : 0;
            const name = h > 0 ? (h + 'p') : (bw > 0 ? (Math.round(bw / 1000) + ' kbps') : ('Level ' + (i + 1)));
            levels.push({ index: i, height: h, bitrate: bw, label: name });
          }
          ctx.onHlsLevels(levels, inst);
        });
      }

      inst.on(Hls.Events.LEVEL_UPDATED, (ev, data) => {
        if (serial !== hls.serial) return;
        const details = data && data.details;
        if (details && Array.isArray(details.fragments) && details.fragments.length) {
          const firstFrag = details.fragments[0];
          const lastFrag = details.fragments[details.fragments.length - 1];
          if (typeof firstFrag.start === 'number') hls.minLocalStart = firstFrag.start;
          if (typeof lastFrag.end === 'number') hls.maxLocalEnd = Math.max(hls.maxLocalEnd, lastFrag.end);
        }
        if (details && typeof details.totalduration === 'number') {
          hls.maxLocalEnd = Math.max(hls.maxLocalEnd, details.totalduration);
        }
      });
      if (Hls.Events.FRAG_LOAD_PROGRESS) {
        inst.on(Hls.Events.FRAG_LOAD_PROGRESS, (ev, data) => {
          if (serial !== hls.serial) return;
          const stats = data && data.stats;
          if (!stats || (stats.loaded || 0) > 0) {
            hls.lastData = Date.now();
          }
        });
      }
      const recoveryStartAt = typeof target === 'number' ? target : 0;
      inst.on(Hls.Events.FRAG_LOADED, (ev, data) => {
        if (serial !== hls.serial) return;
        hls.lastData = Date.now();
        const stats = data && data.frag && data.frag.stats;
        const bytes = stats ? (stats.total || stats.loaded || 0) : 0;
        ctx.recordChunkMetrics(bytes);
        if (data && data.frag && typeof data.frag.end === 'number') {
          hls.maxLocalEnd = Math.max(hls.maxLocalEnd, data.frag.end);
        }
        networkRetries = 0;
        // Only reset session recovery budget after real forward playback progress,
        // so a segment that downloads cleanly but fails to decode/play cannot loop at 0-2s.
        if (video.currentTime > 0 && ctx.displayTime() >= recoveryStartAt + 3.0) {
          hls.sessionRecoveries = 0;
        }
      });
      inst.on(Hls.Events.ERROR, (ev, data) => {
        if (serial !== hls.serial || !data) return;
        if (!data.fatal) {
          const detail = data.details || data.type || 'warning';
          metrics.hlsWarnCount = (metrics.hlsWarnCount || 0) + 1;
          metrics.hlsLastWarn = String(detail);
          return;
        }
        const status = data.response && data.response.code;
        if (adapter.handleHttpError(data, status, serial, hls)) return;
        const resumeAt = getResumeTime();
        if (status === 410) {
          recoverHls(resumeAt, 'HLS session ended early');
          return;
        }
        if (CODEC_ERROR_DETAILS[data.details]) {
          ctx.fallbackFromHls('HLS ' + data.details, resumeAt, { codecError: true });
          return;
        }
        if (data.type === Hls.ErrorTypes.MEDIA_ERROR && mediaRetries < 2) {
          const now = Date.now();
          if (now - lastMediaRecover > 3000) {
            mediaRetries++;
            lastMediaRecover = now;
            metrics.reconnects++;
            metrics.lastReconnectAt = now;
            inst.recoverMediaError();
            return;
          }
        }
        if (data.type === Hls.ErrorTypes.NETWORK_ERROR && networkRetries < 2) {
          networkRetries++;
          metrics.reconnects++;
          metrics.lastReconnectAt = Date.now();
          inst.startLoad();
          return;
        }
        recoverHls(resumeAt, 'HLS ' + (data.details || 'error'));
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
    ctx.attachSubtitleTracks();
    if (ctx.onRealign) ctx.onRealign();
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.startHlsStream = startHlsStream;
})();
