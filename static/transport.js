/* Playback stream transports (direct, HLS segmented, MediaSource buffered, and classic pipe). */
(function () {
  'use strict';

  const MSE_AHEAD_MAX = 90;      // stop pulling once this much is buffered ahead
  const MSE_AHEAD_RESUME = 30;   // pull again when the reserve falls to this
  const MSE_BEHIND_KEEP = 30;    // seconds kept behind the playhead for back-seeks
  const MSE_POLL_MS = 500;
  const MSE_QUEUE_MAX = 8;
  const MSE_HEADER_MAX = 2 * 1024 * 1024;

  // A stream that ends right after the last reconnect is failing, not idling.
  const RECONNECT_QUICK_MS = 5000;
  const RECONNECT_QUICK_MAX = 3;
  const STALL_WATCH_MS = 10000;
  const MAX_TRANSITIONS = 20;
  const STATES = {
    IDLE: 'IDLE',
    LOADING: 'LOADING',
    BUFFERING: 'BUFFERING',
    PLAYING: 'PLAYING',
    RECOVERING: 'RECOVERING',
    FALLING_BACK: 'FALLING_BACK',
    FAILED: 'FAILED'
  };

  function sleep(ms) {
    return new Promise(done => setTimeout(done, ms));
  }

  // Tells the server which HLS stream this tab is on, so leaving it frees the encoder.
  const hlsClient = Math.random().toString(36).slice(2) + Date.now().toString(36);
  let hlsSeq = 0;
  let hlsHeld = false;

  function hlsRequestParams() {
    hlsHeld = true;
    return '&client=' + hlsClient + '&seq=' + (++hlsSeq);
  }

  function releaseHls() {
    if (!hlsHeld) return;
    hlsHeld = false;
    const body = JSON.stringify({ client: hlsClient, seq: hlsSeq });
    if (navigator.sendBeacon) {
      navigator.sendBeacon('/api/hls/release', new Blob([body], { type: 'application/json' }));
    } else if (window.fetch) {
      fetch('/api/hls/release', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: body,
        keepalive: true
      }).catch(() => {});
    }
  }

  window.addEventListener('pagehide', releaseHls);

  const VALID_TRANSPORT_PREFS = { auto: true, hls: true, mse: true, classic: true };

  function preference() {
    try {
      const raw = String(localStorage.getItem('litejelly_transport') || 'auto').toLowerCase();
      return VALID_TRANSPORT_PREFS[raw] ? raw : 'auto';
    } catch (err) { return 'auto'; }
  }

  function streamUrl(plan, ss) {
    const separator = plan.url.indexOf('?') === -1 ? '?' : '&';
    return plan.url + separator + 'ss=' + ss;
  }

  let hlsAdapterPromise = null;
  function ensureHlsAdapter() {
    if (window.LiteJelly && window.LiteJelly.startHlsStream) {
      return Promise.resolve(window.LiteJelly.startHlsStream);
    }
    if (hlsAdapterPromise) return hlsAdapterPromise;
    hlsAdapterPromise = new Promise(resolve => {
      const script = document.createElement('script');
      script.src = '/static/hls-player.js';
      script.async = true;
      script.onload = () => resolve((window.LiteJelly && window.LiteJelly.startHlsStream) || null);
      script.onerror = () => resolve(null);
      document.head.appendChild(script);
    });
    return hlsAdapterPromise;
  }

  function readU32(bytes, off) {
    return (((bytes[off] << 24) >>> 0) +
      ((bytes[off + 1] << 16) | (bytes[off + 2] << 8) | bytes[off + 3]));
  }

  function readI32(bytes, off) {
    return ((bytes[off] << 24) | (bytes[off + 1] << 16) | (bytes[off + 2] << 8) | bytes[off + 3]);
  }

  function readU64(bytes, off) {
    return readU32(bytes, off) * 4294967296 + readU32(bytes, off + 4);
  }

  function boxType(bytes, off) {
    return String.fromCharCode(bytes[off], bytes[off + 1], bytes[off + 2], bytes[off + 3]);
  }

  function concatBytes(chunks) {
    let total = 0;
    for (let i = 0; i < chunks.length; i++) total += chunks[i].byteLength || 0;
    const out = new Uint8Array(total);
    let pos = 0;
    for (let i = 0; i < chunks.length; i++) {
      out.set(chunks[i], pos);
      pos += chunks[i].byteLength;
    }
    return out;
  }

  // Inspect initial ISO-BMFF moov + moof boxes to measure real stream start PTS
  // after FFmpeg timestamp shifting and B-frame reordering.
  function parseMp4Offsets(bytes) {
    const tracks = {};
    let movieTimescale = 0;
    let seenMoov = false;
    let videoStart = null;
    let audioStart = null;

    function walkContainer(start, end, visit) {
      let pos = start;
      while (pos + 8 <= end) {
        let size = readU32(bytes, pos);
        const type = boxType(bytes, pos + 4);
        let hdr = 8;
        if (size === 1) {
          if (pos + 16 > end) break;
          size = readU64(bytes, pos + 8);
          hdr = 16;
        } else if (size === 0) {
          size = end - pos;
        }
        if (size < hdr || pos + size > end) break;
        visit(type, pos + hdr, pos + size);
        pos += size;
      }
    }

    function parseTrak(start, end) {
      let trackId = null;
      let kind = null;
      let timescale = 0;
      let hasElst = false;
      let elstEmptySec = 0;
      let elstMediaTime = 0;
      walkContainer(start, end, (type, bStart, bEnd) => {
        if (type === 'tkhd' && bStart + 16 <= bEnd) {
          const ver = bytes[bStart];
          const off = ver === 0 ? bStart + 12 : bStart + 20;
          if (off + 4 <= bEnd) trackId = readU32(bytes, off);
        } else if (type === 'edts') {
          walkContainer(bStart, bEnd, (eType, eStart, eEnd) => {
            if (eType !== 'elst' || eStart + 8 > eEnd) return;
            const ver = bytes[eStart];
            const cnt = readU32(bytes, eStart + 4);
            let off = eStart + 8;
            const limit = cnt < 8 ? cnt : 8;
            for (let i = 0; i < limit; i++) {
              let segDur = 0;
              let mediaTime = 0;
              if (ver === 1) {
                if (off + 20 > eEnd) break;
                segDur = readU64(bytes, off);
                mediaTime = readI32(bytes, off + 8) * 4294967296 + readU32(bytes, off + 12);
                off += 20;
              } else {
                if (off + 12 > eEnd) break;
                segDur = readU32(bytes, off);
                mediaTime = readI32(bytes, off + 4);
                off += 12;
              }
              hasElst = true;
              if (mediaTime === -1) {
                if (movieTimescale > 0) elstEmptySec += segDur / movieTimescale;
              } else {
                elstMediaTime = mediaTime;
                break;
              }
            }
          });
        } else if (type === 'mdia') {
          walkContainer(bStart, bEnd, (mType, mStart, mEnd) => {
            if (mType === 'mdhd' && mStart + 16 <= mEnd) {
              const ver = bytes[mStart];
              const off = ver === 0 ? mStart + 12 : mStart + 20;
              if (off + 4 <= mEnd) timescale = readU32(bytes, off);
            } else if (mType === 'hdlr' && mStart + 12 <= mEnd) {
              kind = boxType(bytes, mStart + 8);
            }
          });
        }
      });
      if (trackId !== null && !tracks[trackId]) {
        tracks[trackId] = { kind: kind, timescale: timescale, defaultDuration: 0, hasElst: hasElst, elstEmptySec: elstEmptySec, elstMediaTime: elstMediaTime };
      } else if (trackId !== null) {
        if (kind) tracks[trackId].kind = kind;
        if (timescale) tracks[trackId].timescale = timescale;
        if (hasElst) {
          tracks[trackId].hasElst = true;
          tracks[trackId].elstEmptySec = elstEmptySec;
          tracks[trackId].elstMediaTime = elstMediaTime;
        }
      }
    }

    function parseMoov(start, end) {
      seenMoov = true;
      walkContainer(start, end, (type, bStart, bEnd) => {
        if (type === 'mvhd' && bStart + 16 <= bEnd) {
          const ver = bytes[bStart];
          const off = ver === 1 ? bStart + 20 : bStart + 12;
          if (off + 4 <= bEnd) movieTimescale = readU32(bytes, off);
        } else if (type === 'trak') {
          parseTrak(bStart, bEnd);
        } else if (type === 'mvex') {
          walkContainer(bStart, bEnd, (mType, mStart, mEnd) => {
            if (mType === 'trex' && mStart + 16 <= mEnd) {
              const tid = readU32(bytes, mStart + 4);
              const defDur = readU32(bytes, mStart + 12);
              if (!tracks[tid]) tracks[tid] = { kind: null, timescale: 0, defaultDuration: defDur, hasElst: false, elstEmptySec: 0, elstMediaTime: 0 };
              else tracks[tid].defaultDuration = defDur;
            }
          });
        }
      });
    }

    function parseTraf(start, end) {
      let trackId = null;
      let tfDefaultDur = null;
      let baseDecode = 0;
      let hasTfdt = false;
      let minSamplePts = null;

      walkContainer(start, end, (type, bStart, bEnd) => {
        if (type === 'tfhd' && bStart + 8 <= bEnd) {
          const flags = ((bytes[bStart + 1] << 16) | (bytes[bStart + 2] << 8) | bytes[bStart + 3]);
          trackId = readU32(bytes, bStart + 4);
          let off = bStart + 8;
          if (flags & 0x01) off += 8;
          if (flags & 0x02) off += 4;
          if ((flags & 0x08) && off + 4 <= bEnd) tfDefaultDur = readU32(bytes, off);
        } else if (type === 'tfdt' && bStart + 8 <= bEnd) {
          const ver = bytes[bStart];
          if (ver === 0) {
            baseDecode = readU32(bytes, bStart + 4);
            hasTfdt = true;
          } else if (bStart + 12 <= bEnd) {
            baseDecode = readU64(bytes, bStart + 4);
            hasTfdt = true;
          }
        } else if (type === 'trun' && bStart + 8 <= bEnd) {
          const ver = bytes[bStart];
          const flags = ((bytes[bStart + 1] << 16) | (bytes[bStart + 2] << 8) | bytes[bStart + 3]);
          const count = readU32(bytes, bStart + 4);
          let off = bStart + 8;
          if (flags & 0x01) off += 4;
          if (flags & 0x04) off += 4;
          const trackInfo = trackId !== null ? tracks[trackId] : null;
          const durFallback = tfDefaultDur !== null ? tfDefaultDur : (trackInfo ? trackInfo.defaultDuration : 0);
          const limit = count < 64 ? count : 64;
          let cumDur = 0;
          for (let i = 0; i < limit; i++) {
            let d = durFallback;
            let c = 0;
            if (flags & 0x100) {
              if (off + 4 > bEnd) break;
              d = readU32(bytes, off);
              off += 4;
            }
            if (flags & 0x200) {
              if (off + 4 > bEnd) break;
              off += 4;
            }
            if (flags & 0x400) {
              if (off + 4 > bEnd) break;
              off += 4;
            }
            if (flags & 0x800) {
              if (off + 4 > bEnd) break;
              c = ver === 0 ? readU32(bytes, off) : readI32(bytes, off);
              off += 4;
            }
            const samplePts = cumDur + c;
            if (minSamplePts === null || samplePts < minSamplePts) minSamplePts = samplePts;
            cumDur += d;
          }
        }
      });

      if (trackId === null || !hasTfdt) return;
      const track = tracks[trackId];
      if (!track || !track.timescale) return;
      const firstPts = baseDecode + (minSamplePts !== null ? minSamplePts : 0);
      let sec = firstPts / track.timescale;
      if (track.hasElst) {
        sec = Math.max(0, sec - (track.elstMediaTime / track.timescale) + track.elstEmptySec);
      }
      if (track.kind === 'vide' && videoStart === null) videoStart = sec;
      if (track.kind === 'soun' && audioStart === null) audioStart = sec;
    }

    walkContainer(0, bytes.byteLength, (type, bStart, bEnd) => {
      if (type === 'moov') {
        parseMoov(bStart, bEnd);
      } else if (type === 'moof') {
        walkContainer(bStart, bEnd, (mType, mStart, mEnd) => {
          if (mType === 'traf') parseTraf(mStart, mEnd);
        });
      }
    });

    let hasVideo = false;
    let hasAudio = false;
    const ids = Object.keys(tracks);
    for (let i = 0; i < ids.length; i++) {
      const k = tracks[ids[i]].kind;
      if (k === 'vide') hasVideo = true;
      else if (k === 'soun') hasAudio = true;
    }
    const complete = seenMoov &&
      (!hasVideo || videoStart !== null) &&
      (!hasAudio || audioStart !== null);

    return {
      seenMoov: seenMoov,
      complete: complete,
      videoStart: videoStart,
      audioStart: audioStart
    };
  }

  function createTransport(deps) {
    const state = deps.state;
    const session = deps.session;
    const video = deps.video;

    const mse = {
      source: null, buffer: null, objectUrl: null, reader: null,
      queue: [], serial: 0, plan: null, quotaRetries: 0, lastData: 0,
      cleanups: []
    };
    const hls = {
      instance: null, serial: 0, anchor: 0, minLocalStart: 0, maxLocalEnd: 0,
      lastData: 0, sessionRecoveries: 0, busyRetries: 0, recoverFn: null, native: false, plan: null
    };
    const failureState = { videoId: '', hls: 0, mse: 0, transcodeRetryId: '' };
    const clock = {
      anchor: 0, bias: 0, lastCommittedMediaTime: 0,
      videoStartPts: null, audioStartPts: null, avDeltaMs: null
    };
    const transitions = [];
    let phase = STATES.IDLE;
    const reconnect = { last: 0, quick: 0 };
    let stallOriginTime = null;
    const metrics = {
      bytes: 0, throughputBps: 0, streamTtfbMs: null,
      reconnects: 0, lastReconnectAt: 0,
      stallChecks: 0, lastStallCheckAt: 0, lastTimeJumpSec: 0,
      lastFallback: '', hlsWarnCount: 0, hlsLastWarn: '', sampleAt: 0, sampleBytes: 0,
      appliedOffset: null, timelineBias: 0,
      videoStartPts: null, audioStartPts: null, avDeltaMs: null
    };

    function transition(next, reason) {
      const target = next || STATES.IDLE;
      if (phase === target && !reason) return;
      const from = phase;
      phase = target;
      transitions.push({
        at: Date.now(),
        from: from,
        to: target,
        transport: state.transport || '',
        reason: reason ? String(reason).slice(0, 120) : ''
      });
      if (transitions.length > MAX_TRANSITIONS) {
        transitions.splice(0, transitions.length - MAX_TRANSITIONS);
      }
    }

    function resetFailures() {
      failureState.hls = 0;
      failureState.mse = 0;
      failureState.transcodeRetryId = '';
    }

    function claimCompatRetry(videoId) {
      if (!videoId || failureState.transcodeRetryId === videoId) return false;
      failureState.transcodeRetryId = videoId;
      return true;
    }

    function getFailureCounts() {
      return { hls: failureState.hls, mse: failureState.mse };
    }

    const CODEC_ERROR_RE = /bufferAppendingError|bufferIncompatibleCodecsError|manifestIncompatibleCodecsError|SourceBuffer error|append failed|fragParsingError|MediaSource refused/i;

    function shouldTranscodeFallback(plan, reason, opts) {
      if (!plan || plan.ext_hls_vod || plan.native_seek) return false;
      if (typeof deps.onCodecFallback !== 'function') return false;
      if (plan.mode !== 'remux' && plan.video_action !== 'copy') return false;
      if (failureState.transcodeRetryId === plan.id) return false;
      return !!((opts && opts.codecError) || CODEC_ERROR_RE.test(String(reason || '')));
    }

    function syncFailureScope(videoId) {
      if (!videoId) return;
      if (failureState.videoId && failureState.videoId !== videoId) {
        resetFailures();
      }
      failureState.videoId = videoId;
    }

    function recordFailure(kind) {
      if (kind === 'hls') failureState.hls = (failureState.hls || 0) + 1;
      else if (kind === 'mse') failureState.mse = (failureState.mse || 0) + 1;
    }

    function resetClockMetrics(resetCommitted) {
      clock.anchor = 0;
      clock.bias = 0;
      clock.videoStartPts = null;
      clock.audioStartPts = null;
      clock.avDeltaMs = null;
      if (resetCommitted) clock.lastCommittedMediaTime = 0;
      metrics.appliedOffset = null;
      metrics.timelineBias = 0;
      metrics.videoStartPts = null;
      metrics.audioStartPts = null;
      metrics.avDeltaMs = null;
    }

    function resetMetrics() {
      stallOriginTime = null;
      metrics.bytes = 0;
      metrics.throughputBps = 0;
      metrics.streamTtfbMs = null;
      metrics.reconnects = 0;
      metrics.lastReconnectAt = 0;
      metrics.stallChecks = 0;
      metrics.lastStallCheckAt = 0;
      metrics.lastTimeJumpSec = 0;
      metrics.lastFallback = '';
      metrics.hlsWarnCount = 0;
      metrics.hlsLastWarn = '';
      metrics.sampleAt = 0;
      metrics.sampleBytes = 0;
      resetClockMetrics(true);
      hls.sessionRecoveries = 0;
      hls.busyRetries = 0;
    }

    function runMseCleanups() {
      const list = mse.cleanups;
      mse.cleanups = [];
      for (let i = 0; i < list.length; i++) {
        try { list[i](); } catch (err) { /* ignore */ }
      }
    }

    function cancelMseReader() {
      const reader = mse.reader;
      mse.reader = null;
      if (!reader) return;
      try {
        const cancelled = reader.cancel();
        if (cancelled && typeof cancelled.catch === 'function') cancelled.catch(() => {});
      } catch (err) { /* already closed */ }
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
      if (failureState.mse >= 2 || preference() === 'classic') return false;
      if (!window.MediaSource || typeof MediaSource.isTypeSupported !== 'function') return false;
      if (!window.fetch || !window.ReadableStream || !window.URL || !URL.createObjectURL) return false;
      try { return MediaSource.isTypeSupported(plan.mime); } catch (err) { return false; }
    }

    function nativeHlsSupported() {
      if (!video || !video.canPlayType) return false;
      return !!(video.canPlayType('application/vnd.apple.mpegurl') ||
        video.canPlayType('application/x-mpegURL'));
    }

    function hlsSupported(plan) {
      if (!plan || !plan.hls_url || plan.native_seek) return false;
      if (failureState.hls >= 2 || preference() === 'classic') return false;
      return !!((window.MediaSource && window.fetch) || nativeHlsSupported());
    }

    function hlsActive() {
      return state.transport === 'hls' && (!!hls.instance || hls.native);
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

    function allBufferedRanges() {
      const ranges = video.buffered;
      const list = [];
      for (let i = 0; i < ranges.length; i++) {
        list.push({ start: ranges.start(i), end: ranges.end(i) });
      }
      return list;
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

    function teardownHls() {
      hls.serial++;
      if (hls.instance) {
        try { hls.instance.destroy(); } catch (err) { /* ignore */ }
      }
      hls.instance = null;
      hls.native = false;
      hls.anchor = 0;
      hls.minLocalStart = 0;
      hls.maxLocalEnd = 0;
      hls.lastData = 0;
      hls.recoverFn = null;
      hls.plan = null;
    }

    function resumeTime() {
      if (state.restartAt !== null) return Math.max(0, state.restartAt);
      if (video.readyState > 0 && video.currentTime > 0) {
        const cur = effectiveTime(video.currentTime);
        if (cur > 0) clock.lastCommittedMediaTime = cur;
        return cur;
      }
      if (session.target && session.target > 0) return session.target;
      if (clock.lastCommittedMediaTime > 0) return clock.lastCommittedMediaTime;
      return Math.max(0, deps.displayTime() || 0);
    }

    function teardown() {
      teardownHls();
      releaseHls();
      mse.serial++;
      runMseCleanups();
      cancelMseReader();
      session.cancel('stream');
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
      if (!session.active) transition(STATES.IDLE, 'teardown');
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
          fallback('buffer quota exhausted', resumeTime());
        }
      } catch (err) {
        fallback('eviction failed: ' + (err && err.name), resumeTime());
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
        fallback('append failed: ' + (err && err.name), resumeTime());
      }
    }

    function waitUntilResumable(serial) {
      if (!video.paused || bufferedAhead() <= MSE_AHEAD_RESUME) return Promise.resolve(true);
      return new Promise(done => {
        let timer = null;
        let finished = false;
        function cleanup() {
          if (finished) return;
          finished = true;
          video.removeEventListener('play', check);
          clearInterval(timer);
          const idx = mse.cleanups.indexOf(cleanup);
          if (idx !== -1) mse.cleanups.splice(idx, 1);
        }
        function check() {
          if (serial !== mse.serial || !active()) {
            cleanup();
            done(false);
            return;
          }
          if (!video.paused || bufferedAhead() <= MSE_AHEAD_RESUME) {
            cleanup();
            done(true);
          }
        }
        mse.cleanups.push(cleanup);
        video.addEventListener('play', check);
        timer = setInterval(check, MSE_POLL_MS);
      });
    }

    async function resolveVerifiedLanding(plan, target, forward, operation, serial) {
      for (let attempt = 0; attempt < 5; attempt++) {
        const point = await deps.resolveLanding(plan, target, forward,
          operation ? operation.signal : undefined);
        if (operation && !session.current(operation)) return null;
        if (serial !== undefined && serial !== mse.serial) return null;
        if (!active()) return null;
        if (point.verified) return point;
        await sleep(1500);
        if (operation && !session.current(operation)) return null;
        if (serial !== undefined && serial !== mse.serial) return null;
        if (!active()) return null;
      }
      return null;
    }

    async function onStreamEnd(serial) {
      while (serial === mse.serial && active() && (mse.queue.length || mse.buffer.updating)) {
        await sleep(100);
      }
      if (serial !== mse.serial || !active()) return;
      const duration = deps.displayDuration();
      let range = bufferedRangeAt(video.currentTime);
      let end = range ? range.end : 0;
      const hasMedia = !!(range && end > 0);
      if ((duration && ((range && end >= duration - 2) ||
          (!range && deps.displayTime() >= duration - 2))) ||
          (!duration && hasMedia)) {
        try { mse.source.endOfStream(); } catch (err) { /* already ended */ }
        return;
      }
      // Do not churn reconnects while paused with ample buffered ahead.
      if (video.paused && bufferedAhead() > MSE_AHEAD_RESUME) {
        const ready = await waitUntilResumable(serial);
        if (!ready || serial !== mse.serial || !active()) return;
        range = bufferedRangeAt(video.currentTime);
        end = range ? range.end : 0;
        if (!duration || (range && end >= duration - 2)) {
          try { mse.source.endOfStream(); } catch (err) { /* already ended */ }
          return;
        }
      }
      const resumeAt = range ? range.end : Math.max(0, resumeTime());
      if ((resumeAt > 0 || !range) && streamMayReconnect()) {
        metrics.reconnects++;
        metrics.lastReconnectAt = Date.now();
        transition(STATES.RECOVERING, 'mse stream ended early');
        const point = await resolveVerifiedLanding(mse.plan, resumeAt, false, null, serial);
        if (serial !== mse.serial || !active()) return;
        if (!point) {
          watchStall();
          return;
        }
        pump(point, resumeAt);
      } else {
        fallback('stream keeps ending early', resumeTime());
      }
    }

    async function stampAndFlushHeader(buffer, operation, serial, point, target, headChunks) {
      if (serial !== mse.serial || !active()) return false;
      const headBytes = headChunks.length === 1 ? headChunks[0] : concatBytes(headChunks);
      const parsed = parseMp4Offsets(headBytes);
      const videoStart = parsed.videoStart !== null ? parsed.videoStart : 0;
      const rawAnchor = point.landing - videoStart;
      const anchor = Math.max(0, rawAnchor);

      await idle(buffer, operation);
      if (serial !== mse.serial || !active()) return false;
      try {
        buffer.abort();
      } catch (err) {
        fallback('SourceBuffer reset failed: ' + err.name, target);
        return false;
      }
      // Trim stale buffered frames that overlap the incoming reconnect segment
      // without touching data currently playing under the playhead.
      const buf = buffer.buffered;
      if (buf && buf.length) {
        const maxEnd = buf.end(buf.length - 1);
        const removeStart = Math.max(anchor, (video.currentTime || 0) + 0.25);
        if (maxEnd > removeStart + 0.02) {
          try {
            buffer.remove(removeStart, maxEnd);
            await idle(buffer, operation);
            if (serial !== mse.serial || !active()) return false;
          } catch (err) { /* ignore remove failure; append proceeds */ }
        }
      }
      try {
        buffer.timestampOffset = anchor;
      } catch (err) {
        fallback('SourceBuffer reset failed: ' + err.name, target);
        return false;
      }
      clock.anchor = anchor;
      clock.bias = anchor - rawAnchor;
      clock.videoStartPts = parsed.videoStart;
      clock.audioStartPts = parsed.audioStart;
      clock.avDeltaMs = (parsed.videoStart !== null && parsed.audioStart !== null)
        ? Math.round((parsed.videoStart - parsed.audioStart) * 1000)
        : null;
      metrics.appliedOffset = anchor;
      metrics.timelineBias = clock.bias;
      metrics.videoStartPts = clock.videoStartPts;
      metrics.audioStartPts = clock.audioStartPts;
      metrics.avDeltaMs = clock.avDeltaMs;
      mse.queue.push(headBytes);
      flush();
      if (deps.onRealign) deps.onRealign();
      return true;
    }

    async function pump(point, target) {
      const buffer = mse.buffer;
      const plan = mse.plan;
      if (!buffer || !plan || !active()) return;
      // Always cancel the active reader before aborting the fetch controller
      // so Chromium does not reject body.cancel() with an unhandled AbortError.
      cancelMseReader();
      const operation = session.next('stream');
      const serial = ++mse.serial;
      mse.lastData = Date.now();
      mse.queue = [];

      let response;
      const reqStart = Date.now();
      let gotFirstByte = false;
      try {
        // mse=1: MediaSource needs a different MP4 layout from a plain <video src>.
        response = await fetch(streamUrl(plan, point.ss) + '&mse=1', {
          credentials: 'same-origin',
          cache: 'no-store',
          signal: operation.signal
        });
        if (!response.ok || !response.body) {
          if (response.status === 503) {
            deps.showToast('The server is busy transcoding. Waiting for a free slot\u2026', 5000);
          }
          throw new Error('HTTP ' + response.status);
        }
      } catch (err) {
        if (serial !== mse.serial || !active()) return;
        if (bufferedAhead() > 0.5 || streamMayReconnect()) {
          await sleep(1500);
          if (serial !== mse.serial || !active()) return;
          const fresh = await resolveVerifiedLanding(plan, target, false, null, serial);
          if (serial !== mse.serial || !active()) return;
          if (fresh) pump(fresh, target);
          else watchStall();
          return;
        }
        fallback('stream request failed: ' + err.message, target);
        return;
      }
      if (serial !== mse.serial) {
        try {
          const cancelled = response.body.cancel();
          if (cancelled && typeof cancelled.catch === 'function') cancelled.catch(() => {});
        } catch (err) { /* ignore */ }
        return;
      }
      const reader = response.body.getReader();
      mse.reader = reader;

      let headerDone = false;
      let headChunks = [];
      let headLen = 0;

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
        recordChunkMetrics(chunkBytes);
        mse.lastData = now;

        if (!headerDone) {
          headChunks.push(result.value);
          headLen += chunkBytes;
          const probeBytes = headChunks.length === 1 ? headChunks[0] : concatBytes(headChunks);
          const parsed = parseMp4Offsets(probeBytes);
          if (parsed.complete || headLen >= MSE_HEADER_MAX) {
            headerDone = true;
            const ok = await stampAndFlushHeader(buffer, operation, serial, point, target, [probeBytes]);
            headChunks = [];
            if (!ok) return;
          }
        } else {
          mse.queue.push(result.value);
          flush();
        }
      }
      if (!headerDone && headChunks.length && serial === mse.serial && active()) {
        const ok = await stampAndFlushHeader(buffer, operation, serial, point, target, headChunks);
        if (!ok) return;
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
      fallback('SourceBuffer error', resumeTime());
    }

    function watchStall() {
      if ((state.transport !== 'mse' && state.transport !== 'hls') || !session.active) return;
      clearTimeout(state.stallTimer);
      state.stallTimer = setTimeout(checkStall, STALL_WATCH_MS);
    }

    function checkStall() {
      state.stallTimer = null;
      const plan = state.playback;
      if (state.transport === 'hls') {
        if (!plan || !hlsActive() || video.paused || video.seeking) return;
        if (bufferedAhead() > 0.5) return;
        if (hls.lastData && Date.now() - hls.lastData < STALL_WATCH_MS) { watchStall(); return; }
        metrics.stallChecks++;
        metrics.lastStallCheckAt = Date.now();
        const at = resumeTime();
        transition(STATES.RECOVERING, 'HLS stream stalled');
        if (typeof hls.recoverFn === 'function') hls.recoverFn(at, 'HLS stream stalled');
        else fallbackFromHls('HLS stream stalled', at);
        return;
      }
      if (!plan || !active() || video.paused || video.seeking) return;
      if (bufferedAhead() > 0.5) return;
      if (Date.now() - mse.lastData < STALL_WATCH_MS) { watchStall(); return; }
      metrics.stallChecks++;
      metrics.lastStallCheckAt = Date.now();
      const target = resumeTime();
      transition(STATES.RECOVERING, 'MSE stream stalled');
      const operation = session.next('source');
      resolveVerifiedLanding(plan, target, false, operation, mse.serial).then(point => {
        if (!session.current(operation) || !active() || video.paused) return;
        if (!point) {
          watchStall();
          return;
        }
        pump(point, target);
      }).catch(() => {});
    }

    function describe() {
      if (state.transport === 'hls') return 'Delivery: segmented HLS stream (reconnect-safe cache)';
      if (state.transport === 'mse') return 'Delivery: buffered stream (seeks inside the buffer are instant)';
      if (state.transport === 'classic') return 'Delivery: classic stream (each seek restarts the pipe)';
      return 'Delivery: direct file';
    }

    function syncBadgeTooltip(plan) {
      if (state.playback === plan && deps.osdBadge) {
        deps.osdBadge.title = deps.describePipeline(plan) + '\n' + describe();
      }
    }

    function reportFallback(fromMode, toMode, reason, resumeAt, eventName) {
      if (typeof deps.reportDiag !== 'function') return;
      const plan = state.playback;
      const codec = plan
        ? ((plan.video_codec || '') + (plan.audio_codec ? '/' + plan.audio_codec : ''))
        : '';
      const extId = (plan && plan.id && plan.id.indexOf('ext:') === 0)
        ? (plan.id.split(':')[1] || '')
        : '';
      const payload = {
        from_mode: String(fromMode || '').slice(0, 24),
        to_mode: String(toMode || '').slice(0, 24),
        reason: String(reason || '').slice(0, 120),
        codec: codec.slice(0, 32),
        resume_sec: Math.max(0, Math.round((typeof resumeAt === 'number' ? resumeAt : 0) * 10) / 10)
      };
      if (extId) payload.ext_id = extId.slice(0, 48);
      if (plan && plan.server) payload.server = String(plan.server).slice(0, 48);
      if (eventName) payload.event = String(eventName).slice(0, 32);
      try {
        deps.reportDiag(payload);
      } catch (err) { /* diagnostics never break playback */ }
    }

    function fallbackFromHls(reason, resumeAt, opts) {
      if (state.transport !== 'hls') return;
      const plan = state.playback;
      const target = (typeof resumeAt === 'number' && resumeAt > 0) ? resumeAt : resumeTime();
      if (shouldTranscodeFallback(plan, reason, opts)) {
        failureState.transcodeRetryId = plan.id;
        metrics.lastFallback = 'transcode: ' + (reason || 'codec error');
        transition(STATES.FALLING_BACK, 'codec fallback -> transcode: ' + (reason || 'codec error'));
        reportFallback('hls', 'transcode', reason || 'codec error', target);
        teardownHls();
        releaseHls();
        session.target = target;
        deps.onCodecFallback(target, reason);
        return;
      }
      recordFailure('hls');
      metrics.lastFallback = reason || 'hls fallback';
      transition(STATES.FALLING_BACK, reason || 'hls fallback');
      teardownHls();
      releaseHls();
      if (window.console && console.warn) console.warn('HLS fallback: ' + reason);
      if (!plan) return;
      if (plan.ext_hls_vod) {
        if (typeof deps.onServerFallback === 'function' && deps.onServerFallback(plan, target, reason || 'external HLS failed')) {
          reportFallback('hls', 'failed', reason || 'external HLS failed', target, 'auto_server_fallback');
          return;
        }
        transition(STATES.FAILED, reason || 'external HLS failed');
        reportFallback('hls', 'failed', reason || 'external HLS failed', target);
        if (deps.showBuffering) deps.showBuffering(false);
        deps.showToast('HLS failed: ' + (reason || 'error'), 6000);
        return;
      }
      session.target = target;
      const operation = session.next('source');
      if (supported(plan)) {
        state.transport = 'mse';
        reportFallback('hls', 'mse', reason || 'hls fallback', target);
        loadMse(target, true, false, operation, true).then(() => syncBadgeTooltip(plan));
      } else {
        state.transport = 'classic';
        reportFallback('hls', 'classic', reason || 'hls fallback', target);
        deps.showToast('Switched to classic streaming', 3000);
        loadClassic(target, false, operation, true).then(() => syncBadgeTooltip(plan));
      }
    }

    function recordChunkMetrics(chunkBytes) {
      if (!chunkBytes) return;
      const now = Date.now();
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
    }

    async function loadHls(target, initial, forward, operation) {
      const plan = state.playback;
      const startFn = await ensureHlsAdapter();
      if (!session.current(operation) || state.playback !== plan) return;
      if (!startFn) {
        fallbackFromHls('Could not load HLS adapter', target);
        return;
      }
      await startFn({
        plan: plan,
        target: target,
        initial: initial,
        forward: forward,
        operation: operation,
        state: state,
        session: session,
        video: video,
        hls: hls,
        metrics: metrics,
        hlsActive: hlsActive,
        isBuffered: isBuffered,
        nativeHlsSupported: nativeHlsSupported,
        teardownHls: teardownHls,
        hlsRequestParams: hlsRequestParams,
        fallbackFromHls: fallbackFromHls,
        recordChunkMetrics: recordChunkMetrics,
        resolveLanding: deps.resolveLanding,
        beginPlayback: deps.beginPlayback,
        attachSubtitleTracks: deps.attachSubtitleTracks,
        showBuffering: deps.showBuffering,
        showToast: deps.showToast,
        displayTime: deps.displayTime,
        resumeTime: resumeTime,
        onTransition: transition,
        onRealign: deps.onRealign,
        onHlsLevels: deps.onHlsLevels
      });
    }

    async function loadClassic(target, forward, operation, reattachSubs) {
      const plan = state.playback;
      const point = await deps.resolveLanding(plan, target, forward, operation.signal);
      if (!session.current(operation) || state.playback !== plan) return;
      state.offset = point.landing;
      resetClockMetrics(false);
      clock.anchor = point.landing;
      metrics.appliedOffset = point.landing;
      video.src = streamUrl(plan, point.ss);
      deps.beginPlayback(video, operation);
      deps.attachSubtitleTracks(!!reattachSubs);
      if (deps.onRealign) deps.onRealign();
    }

    async function loadMse(target, initial, forward, operation, reattachSubs) {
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
      deps.attachSubtitleTracks(!!reattachSubs);
    }

    function fallback(reason, resumeAt, opts) {
      if (state.transport !== 'mse') return;
      const plan = state.playback;
      const target = (typeof resumeAt === 'number' && resumeAt > 0) ? resumeAt : resumeTime();
      if (shouldTranscodeFallback(plan, reason, opts)) {
        failureState.transcodeRetryId = plan.id;
        metrics.lastFallback = 'transcode: ' + (reason || 'codec error');
        transition(STATES.FALLING_BACK, 'codec fallback -> transcode: ' + (reason || 'codec error'));
        reportFallback('mse', 'transcode', reason || 'codec error', target);
        teardown();
        session.target = target;
        deps.onCodecFallback(target, reason);
        return;
      }
      recordFailure('mse');
      metrics.lastFallback = reason || 'fallback';
      transition(STATES.FALLING_BACK, reason || 'mse fallback');
      reportFallback('mse', 'classic', reason || 'mse fallback', target);
      teardown();
      state.transport = 'classic';
      if (window.console && console.warn) console.warn('MediaSource fallback: ' + reason);
      deps.showToast('Switched to classic streaming', 3000);
      if (!plan) return;
      session.target = target;
      const operation = session.next('source');
      loadClassic(target, false, operation, true).then(() => syncBadgeTooltip(plan));
    }

    async function load(time, initial, forward) {
      const plan = state.playback;
      if (!plan) return;
      const target = Math.max(0, time || 0);
      const operation = session.next('source');
      if (initial) resetMetrics();
      if (initial) {
        syncFailureScope(plan.id);
        transition(STATES.LOADING, 'open ' + (plan.native_seek ? 'direct' : 'stream'));
      }

      if (plan.native_seek) {
        state.offset = 0;
        resetClockMetrics(initial);
        metrics.appliedOffset = 0;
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
          const pref = preference();
          if (pref === 'classic') {
            state.transport = 'classic';
          } else if (pref === 'mse') {
            if (supported(plan)) state.transport = 'mse';
            else if (hlsSupported(plan)) {
              state.transport = 'hls';
              if (deps.showToast) deps.showToast('MSE unavailable for this file; using HLS', 2500);
            } else {
              state.transport = 'classic';
              if (deps.showToast) deps.showToast('MSE unavailable for this file; using classic streaming', 2500);
            }
          } else if (pref === 'hls') {
            if (hlsSupported(plan)) state.transport = 'hls';
            else if (supported(plan)) {
              state.transport = 'mse';
              if (deps.showToast) deps.showToast('HLS unavailable for this file; using MSE', 2500);
            } else {
              state.transport = 'classic';
              if (deps.showToast) deps.showToast('HLS unavailable for this file; using classic streaming', 2500);
            }
          } else {
            if (hlsSupported(plan)) state.transport = 'hls';
            else state.transport = supported(plan) ? 'mse' : 'classic';
          }
        }
        if (state.transport === 'hls') await loadHls(target, initial, forward, operation);
        else if (state.transport === 'mse') await loadMse(target, initial, forward, operation);
        else await loadClassic(target, forward, operation);
      }
      if (initial) syncBadgeTooltip(plan);
    }

    function handleEarlyEnd(plan) {
      const duration = deps.displayDuration();
      const at = deps.displayTime();
      // Never treat an ended event as completion if playback errored, failed,
      // is recovering/falling back, or never established a valid duration.
      if (video.error || phase === STATES.FAILED || phase === STATES.FALLING_BACK ||
          phase === STATES.RECOVERING) {
        deps.showBuffering(false);
        return true;
      }
      const stopMsg = plan && plan.is_extension
        ? 'Playback stopped early \u2014 try again or pick another server'
        : 'Playback stopped early \u2014 try again';
      if (!isFinite(duration) || duration <= 0) {
        deps.showBuffering(false);
        if (plan && plan.is_extension && typeof deps.onServerFallback === 'function' &&
            deps.onServerFallback(plan, at, 'ended with unknown duration')) {
          reportFallback(state.transport || 'direct', 'failed', 'ended with unknown duration', at, 'auto_server_fallback');
          return true;
        }
        transition(STATES.FAILED, 'playback ended with unknown duration');
        reportFallback(state.transport || 'direct', 'failed', 'ended with unknown duration', at, 'early_end');
        deps.showToast(stopMsg, 5000);
        return true;
      }
      if (at <= 0 || at < duration - 5) {
        deps.showBuffering(false);
        const idleState = state.restartAt === null && state.pendingSeek === null && !session.planning();
        if (state.transport === 'classic' && idleState) {
          if (streamMayReconnect()) {
            metrics.reconnects++;
            metrics.lastReconnectAt = Date.now();
            deps.showBuffering(true);
            loadClassic(at, false, session.next('source'));
          } else {
            deps.showToast('The server keeps closing the stream', 5000);
          }
        } else if (state.transport === 'hls' && idleState && hls.recoverFn && streamMayReconnect()) {
          hls.recoverFn(at, 'HLS ended early');
        } else if (idleState) {
          transition(STATES.FAILED, 'playback ended early');
          reportFallback(state.transport || 'direct', 'failed', 'playback ended early', at, 'early_end');
          deps.showToast(stopMsg, 5000);
        }
        return true;
      }
      return false;
    }

    function handleError(errorCode) {
      if (state.transport === 'hls') {
        fallbackFromHls('media error ' + errorCode, resumeTime());
        return true;
      }
      if (state.transport !== 'mse') return false;
      fallback('media error ' + errorCode, resumeTime());
      return true;
    }

    function getDiagnostics() {
      return {
        phase: phase,
        lastResumeTime: clock.lastCommittedMediaTime,
        transitions: transitions.slice(),
        bytes: metrics.bytes,
        throughputBps: metrics.throughputBps,
        streamTtfbMs: metrics.streamTtfbMs,
        reconnects: metrics.reconnects,
        lastReconnectAt: metrics.lastReconnectAt,
        stallChecks: metrics.stallChecks,
        lastStallCheckAt: metrics.lastStallCheckAt,
        lastTimeJumpSec: metrics.lastTimeJumpSec,
        queueDepth: mse.queue.length,
        bufferAhead: Math.max(0, bufferedAhead()),
        bufferedRange: bufferedRangeAt(video.currentTime),
        bufferedRanges: allBufferedRanges(),
        lastDataAgeMs: mse.lastData ? Math.max(0, Date.now() - mse.lastData) : null,
        lastFallback: metrics.lastFallback,
        hlsWarnCount: metrics.hlsWarnCount,
        hlsLastWarn: metrics.hlsLastWarn,
        appliedOffset: metrics.appliedOffset,
        timelineBias: metrics.timelineBias,
        videoStartPts: metrics.videoStartPts,
        audioStartPts: metrics.audioStartPts,
        avDeltaMs: metrics.avDeltaMs
      };
    }

    function effectiveTime(rawTime) {
      const plan = state.playback;
      if (!plan) return 0;
      if (state.restartAt !== null) return state.restartAt;
      const current = (typeof rawTime === 'number' && isFinite(rawTime))
        ? rawTime
        : (video.currentTime || 0);
      let computed;
      if (plan.native_seek) computed = Math.max(0, current);
      else if (state.transport === 'hls') computed = Math.max(0, hls.anchor + current - metrics.timelineBias);
      else if (state.transport === 'mse') computed = Math.max(0, current - metrics.timelineBias);
      else computed = Math.max(0, state.offset + current);
      if (video.readyState > 0 && current > 0 && computed > 0) {
        clock.lastCommittedMediaTime = computed;
      }
      return computed;
    }

    function markStall() {
      if (!state.playback || state.restartAt !== null || state.pendingSeek !== null) return;
      if (stallOriginTime === null) stallOriginTime = resumeTime();
      if (phase === STATES.PLAYING || phase === STATES.LOADING) {
        transition(STATES.BUFFERING, 'waiting');
      }
    }

    function onPlaying() {
      if (!state.playback) { stallOriginTime = null; return; }
      if (stallOriginTime !== null && state.restartAt === null && state.pendingSeek === null) {
        const delta = effectiveTime() - stallOriginTime;
        if (Math.abs(delta) >= 0.05) {
          metrics.lastTimeJumpSec = Math.round(delta * 1000) / 1000;
        }
      }
      stallOriginTime = null;
      transition(STATES.PLAYING, '');
      if (deps.onRealign) deps.onRealign();
    }

    function setHlsLevel(levelIndex) {
      if (!hls.instance) return false;
      const idx = typeof levelIndex === 'number' ? levelIndex : -1;
      hls.instance.currentLevel = idx;
      return true;
    }

    return {
      preference: preference,
      describe: describe,
      supported: supported,
      active: active,
      bufferedRangeAt: bufferedRangeAt,
      watchStall: watchStall,
      markStall: markStall,
      onPlaying: onPlaying,
      teardown: teardown,
      load: load,
      resumeTime: resumeTime,
      resetFailures: resetFailures,
      claimCompatRetry: claimCompatRetry,
      getFailureCounts: getFailureCounts,
      setHlsLevel: setHlsLevel,
      effectiveTime: effectiveTime,
      handleEarlyEnd: handleEarlyEnd,
      handleError: handleError,
      getDiagnostics: getDiagnostics
    };
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.createTransport = createTransport;
  window.LiteJelly.transportPreference = preference;
})();
