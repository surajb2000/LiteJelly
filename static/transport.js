/* Playback stream transports (direct, MediaSource buffered, and classic pipe). */
(function () {
  'use strict';

  const MSE_AHEAD_MAX = 90;      // stop pulling once this much is buffered ahead
  const MSE_AHEAD_RESUME = 30;   // pull again when the reserve falls to this
  const MSE_BEHIND_KEEP = 30;    // seconds kept behind the playhead for back-seeks
  const MSE_POLL_MS = 500;
  const MSE_QUEUE_MAX = 8;

  // A stream that ends right after the last reconnect is failing, not idling.
  const RECONNECT_QUICK_MS = 5000;
  const RECONNECT_QUICK_MAX = 3;
  const STALL_WATCH_MS = 10000;

  function sleep(ms) {
    return new Promise(done => setTimeout(done, ms));
  }

  function preference() {
    try { return localStorage.getItem('litejelly_transport') || 'auto'; }
    catch (err) { return 'auto'; }
  }

  function streamUrl(plan, ss) {
    const separator = plan.url.indexOf('?') === -1 ? '?' : '&';
    return plan.url + separator + 'ss=' + ss;
  }

  function createTransport(deps) {
    const state = deps.state;
    const session = deps.session;
    const video = deps.video;

    const mse = {
      source: null, buffer: null, objectUrl: null, reader: null,
      queue: [], serial: 0, plan: null, quotaRetries: 0, lastData: 0
    };
    const reconnect = { last: 0, quick: 0 };
    const metrics = {
      bytes: 0, throughputBps: 0, streamTtfbMs: null,
      reconnects: 0, lastReconnectAt: 0,
      stallChecks: 0, lastStallCheckAt: 0,
      lastFallback: '', sampleAt: 0, sampleBytes: 0
    };

    function resetMetrics() {
      metrics.bytes = 0;
      metrics.throughputBps = 0;
      metrics.streamTtfbMs = null;
      metrics.reconnects = 0;
      metrics.lastReconnectAt = 0;
      metrics.stallChecks = 0;
      metrics.lastStallCheckAt = 0;
      metrics.lastFallback = '';
      metrics.sampleAt = 0;
      metrics.sampleBytes = 0;
    }

    function streamMayReconnect() {
      const now = Date.now();
      reconnect.quick = now - reconnect.last < RECONNECT_QUICK_MS ? reconnect.quick + 1 : 0;
      reconnect.last = now;
      return reconnect.quick < RECONNECT_QUICK_MAX;
    }

    function resetReconnect() {
      reconnect.last = 0;
      reconnect.quick = 0;
    }

    function supported(plan) {
      if (!plan || !plan.mime || plan.native_seek) return false;
      if (state.mseFailures >= 2 || preference() === 'classic') return false;
      if (!window.MediaSource || typeof MediaSource.isTypeSupported !== 'function') return false;
      if (!window.fetch || !window.ReadableStream || !window.URL || !URL.createObjectURL) return false;
      try { return MediaSource.isTypeSupported(plan.mime); } catch (err) { return false; }
    }

    function active() {
      return state.transport === 'mse' && !!mse.buffer && !!mse.source &&
        mse.source.readyState === 'open';
    }

    function bufferedRangeAt(time) {
      const ranges = video.buffered;
      for (let i = 0; i < ranges.length; i++) {
        if (ranges.start(i) <= time + 0.5 && ranges.end(i) >= time - 0.5) {
          return { start: ranges.start(i), end: ranges.end(i) };
        }
      }
      return null;
    }

    function bufferedAhead() {
      const range = bufferedRangeAt(video.currentTime);
      return range ? range.end - video.currentTime : 0;
    }

    function isBuffered(time) {
      const ranges = video.buffered;
      for (let i = 0; i < ranges.length; i++) {
        if (ranges.start(i) <= time + 0.1 && ranges.end(i) >= time + 1) return true;
      }
      return false;
    }

    function teardown() {
      session.cancel('stream');
      mse.serial++;
      if (mse.reader) { try { mse.reader.cancel(); } catch (err) { /* already closed */ } }
      mse.reader = null;
      mse.queue = [];
      if (mse.buffer) {
        mse.buffer.removeEventListener('updateend', flush);
        mse.buffer.removeEventListener('error', onBufferError);
      }
      if (mse.objectUrl) { try { URL.revokeObjectURL(mse.objectUrl); } catch (err) { /* ignore */ } }
      mse.source = null;
      mse.buffer = null;
      mse.objectUrl = null;
      mse.plan = null;
      mse.quotaRetries = 0;
    }

    function idle(buffer, operation) {
      if (!buffer.updating) return Promise.resolve();
      return new Promise(done => {
        const finish = () => { buffer.removeEventListener('updateend', finish); done(); };
        buffer.addEventListener('updateend', finish, { once: true });
        operation.cleanups.push(finish);
      });
    }

    function evict(now) {
      const buffer = mse.buffer;
      const ranges = video.buffered;
      if (!buffer || !ranges.length) return;
      const last = ranges.end(ranges.length - 1);
      try {
        if (last > now + MSE_AHEAD_MAX + 30) {
          buffer.remove(now + MSE_AHEAD_MAX + 30, Infinity);
        } else if (ranges.start(0) < now - 5) {
          buffer.remove(0, now - 5);
        } else {
          fallback('buffer quota exhausted', deps.displayTime());
        }
      } catch (err) {
        fallback('eviction failed: ' + (err && err.name), deps.displayTime());
      }
    }

    function flush() {
      const buffer = mse.buffer;
      if (!buffer || buffer.updating || !active()) return;
      const now = video.currentTime;
      const ranges = video.buffered;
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
          evict(now);
          return;
        }
        fallback('append failed: ' + (err && err.name), deps.displayTime());
      }
    }

    function onStreamEnd(serial) {
      const finish = () => {
        if (serial !== mse.serial || !active()) return;
        if (mse.queue.length || mse.buffer.updating) { setTimeout(finish, 100); return; }
        const duration = deps.displayDuration();
        const range = bufferedRangeAt(video.currentTime);
        const end = range ? range.end : 0;
        if (!duration || end >= duration - 2) {
          try { mse.source.endOfStream(); } catch (err) { /* already ended */ }
          return;
        }
        if (end > 0 && streamMayReconnect()) {
          metrics.reconnects++;
          metrics.lastReconnectAt = Date.now();
          deps.resolveLanding(mse.plan, end, false).then(point => {
            if (serial === mse.serial && active()) pump(point, end);
          });
        } else {
          fallback('stream keeps ending early', deps.displayTime());
        }
      };
      finish();
    }

    async function pump(point, target) {
      const buffer = mse.buffer;
      const plan = mse.plan;
      if (!buffer || !plan) return;
      const operation = session.next('stream');
      const serial = ++mse.serial;
      mse.lastData = Date.now();
      if (mse.reader) { try { mse.reader.cancel(); } catch (err) { /* already closed */ } }
      mse.reader = null;
      mse.queue = [];

      await idle(buffer, operation);
      if (serial !== mse.serial) return;
      try {
        buffer.abort();
        buffer.timestampOffset = point.landing;
      } catch (err) {
        fallback('SourceBuffer reset failed: ' + err.name, target);
        return;
      }

      let response;
      const reqStart = Date.now();
      let gotFirstByte = false;
      try {
        response = await fetch(streamUrl(plan, point.ss), { cache: 'no-store', signal: operation.signal });
        if (!response.ok || !response.body) throw new Error('HTTP ' + response.status);
      } catch (err) {
        if (serial !== mse.serial) return;
        fallback('stream request failed: ' + err.message, target);
        return;
      }
      if (serial !== mse.serial) {
        try { response.body.cancel(); } catch (err) { /* ignore */ }
        return;
      }
      const reader = response.body.getReader();
      mse.reader = reader;

      for (;;) {
        if (bufferedAhead() > MSE_AHEAD_MAX) {
          while (serial === mse.serial && bufferedAhead() > MSE_AHEAD_RESUME) {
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
        const now = Date.now();
        if (!gotFirstByte) {
          gotFirstByte = true;
          metrics.streamTtfbMs = now - reqStart;
        }
        const chunkBytes = result.value ? (result.value.byteLength || 0) : 0;
        metrics.bytes += chunkBytes;
        if (!metrics.sampleAt) {
          metrics.sampleAt = now;
          metrics.sampleBytes = 0;
        } else {
          metrics.sampleBytes += chunkBytes;
          const elapsed = now - metrics.sampleAt;
          if (elapsed >= 500) {
            const instantBps = (metrics.sampleBytes * 1000) / elapsed;
            metrics.throughputBps = metrics.throughputBps
              ? Math.round(metrics.throughputBps * 0.6 + instantBps * 0.4)
              : Math.round(instantBps);
            metrics.sampleAt = now;
            metrics.sampleBytes = 0;
          }
        }
        mse.lastData = now;
        mse.queue.push(result.value);
        flush();
      }
      mse.reader = null;
      onStreamEnd(serial);
    }

    function openMse(plan, point, target) {
      teardown();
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
          fallback('MediaSource refused ' + plan.mime, target);
          return;
        }
        mse.buffer = buffer;
        buffer.addEventListener('updateend', flush);
        buffer.addEventListener('error', onBufferError);
        pump(point, target);
      }, { once: true });
      video.src = mse.objectUrl;
    }

    function onBufferError() {
      fallback('SourceBuffer error', deps.displayTime());
    }

    function watchStall() {
      if (state.transport !== 'mse' || !session.active) return;
      clearTimeout(state.stallTimer);
      state.stallTimer = setTimeout(checkStall, STALL_WATCH_MS);
    }

    function checkStall() {
      state.stallTimer = null;
      const plan = state.playback;
      if (!plan || !active() || video.paused || video.seeking) return;
      if (bufferedAhead() > 0.5) return;
      if (Date.now() - mse.lastData < STALL_WATCH_MS) { watchStall(); return; }
      metrics.stallChecks++;
      metrics.lastStallCheckAt = Date.now();
      const target = deps.displayTime();
      const operation = session.next('source');
      if (initial) resetMetrics();
      deps.resolveLanding(plan, target, false, operation.signal).then(point => {
        if (!session.current(operation) || !active()) return;
        pump(point, target);
      }).catch(() => {});
    }

    function describe() {
      if (state.transport === 'mse') return 'Delivery: buffered stream (seeks inside the buffer are instant)';
      if (state.transport === 'classic') return 'Delivery: classic stream (each seek restarts the pipe)';
      return 'Delivery: direct file';
    }

    function syncBadgeTooltip(plan) {
      if (state.playback === plan && deps.osdBadge) {
        deps.osdBadge.title = deps.describePipeline(plan) + '\n' + describe();
      }
    }

    async function loadClassic(target, forward, operation) {
      const plan = state.playback;
      const point = await deps.resolveLanding(plan, target, forward, operation.signal);
      if (!session.current(operation) || state.playback !== plan) return;
      state.offset = point.landing;
      video.src = streamUrl(plan, point.ss);
      deps.beginPlayback(video, operation);
      deps.attachSubtitleTracks();
    }

    async function loadMse(target, initial, forward, operation) {
      const plan = state.playback;
      state.offset = 0;
      if (!initial && active()) {
        if (isBuffered(target)) {
          video.currentTime = target;
          return;
        }
        const point = await deps.resolveLanding(plan, target, forward, operation.signal);
        if (!session.current(operation) || state.playback !== plan || !active()) return;
        video.currentTime = target;
        pump(point, target);
        return;
      }
      const point = await deps.resolveLanding(plan, target, forward, operation.signal);
      if (!session.current(operation) || state.playback !== plan) return;
      openMse(plan, point, target);
      deps.beginPlayback(video, operation);
      deps.attachSubtitleTracks();
    }

    function fallback(reason, resumeAt) {
      if (state.transport !== 'mse') return;
      const plan = state.playback;
      state.mseFailures++;
      metrics.lastFallback = reason || 'fallback';
      teardown();
      state.transport = 'classic';
      if (window.console && console.warn) console.warn('MediaSource fallback: ' + reason);
      deps.showToast('Switched to classic streaming', 3000);
      if (!plan) return;
      const operation = session.next('source');
      if (initial) resetMetrics();
      loadClassic(resumeAt, false, operation).then(() => syncBadgeTooltip(plan));
    }

    async function load(time, initial, forward) {
      const plan = state.playback;
      if (!plan) return;
      const target = Math.max(0, time || 0);
      const operation = session.next('source');
      if (initial) resetMetrics();

      if (plan.native_seek) {
        state.offset = 0;
        if (!initial) {
          video.currentTime = target;
          return;
        }
        teardown();
        state.transport = 'direct';
        video.src = plan.url;
        deps.beginPlayback(video, operation);
        deps.attachSubtitleTracks();
      } else {
        if (initial) {
          teardown();
          resetReconnect();
          state.transport = supported(plan) ? 'mse' : 'classic';
        }
        if (state.transport === 'mse') await loadMse(target, initial, forward, operation);
        else await loadClassic(target, forward, operation);
      }
      if (initial) syncBadgeTooltip(plan);
    }

    function handleEarlyEnd(plan) {
      const duration = deps.displayDuration();
      if (plan.native_seek || !duration || deps.displayTime() >= duration - 5) return false;
      deps.showBuffering(false);
      const idleState = state.restartAt === null && state.pendingSeek === null && !session.planning();
      if (state.transport === 'classic' && idleState) {
        if (streamMayReconnect()) {
          metrics.reconnects++;
          metrics.lastReconnectAt = Date.now();
          deps.showBuffering(true);
          loadClassic(deps.displayTime(), false, session.next('source'));
        } else {
          deps.showToast('The server keeps closing the stream', 5000);
        }
      }
      return true;
    }

    function handleError(errorCode) {
      if (state.transport !== 'mse') return false;
      fallback('media error ' + errorCode, deps.displayTime());
      return true;
    }

    function getDiagnostics() {
      return {
        bytes: metrics.bytes,
        throughputBps: metrics.throughputBps,
        streamTtfbMs: metrics.streamTtfbMs,
        reconnects: metrics.reconnects,
        lastReconnectAt: metrics.lastReconnectAt,
        stallChecks: metrics.stallChecks,
        lastStallCheckAt: metrics.lastStallCheckAt,
        queueDepth: mse.queue.length,
        bufferAhead: Math.max(0, bufferedAhead()),
        bufferedRange: bufferedRangeAt(video.currentTime),
        lastDataAgeMs: mse.lastData ? Math.max(0, Date.now() - mse.lastData) : null,
        lastFallback: metrics.lastFallback
      };
    }

    return {
      preference: preference,
      describe: describe,
      supported: supported,
      active: active,
      bufferedRangeAt: bufferedRangeAt,
      watchStall: watchStall,
      teardown: teardown,
      load: load,
      handleEarlyEnd: handleEarlyEnd,
      handleError: handleError,
      getDiagnostics: getDiagnostics
    };
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.createTransport = createTransport;
  window.LiteJelly.transportPreference = preference;
})();
