/* Live playback diagnostics ("Stats") overlay to pinpoint whether
 * buffering or stutter comes from the browser decoder, server, or network.
 */
(function () {
  'use strict';

  const STORAGE_KEY = 'litejelly_stats';
  const RECENT_WINDOW_MS = 8000;
  const READY_LABELS = [
    'No media',
    'Metadata only',
    'Low buffer',
    'Buffering ahead',
    'Ready (enough data)'
  ];
  const NET_LABELS = [
    'Empty',
    'Idle (buffered)',
    'Downloading',
    'No source'
  ];

  function formatRate(bps) {
    if (!bps || bps <= 0) return '--';
    const mbps = (bps * 8) / 1000000;
    if (mbps >= 1) return mbps.toFixed(1) + ' Mbps';
    return Math.round((bps * 8) / 1000) + ' kbps';
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return '0 B';
    if (bytes >= 1024 * 1024 * 1024) return (bytes / (1024 * 1024 * 1024)).toFixed(2) + ' GB';
    if (bytes >= 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
    return Math.round(bytes / 1024) + ' KB';
  }

  function formatPreciseClock(seconds, formatTime) {
    if (!isFinite(seconds) || seconds < 0) return '0:00.0';
    const whole = Math.floor(seconds);
    const tenths = Math.floor((seconds - whole) * 10);
    return formatTime(whole) + '.' + tenths;
  }

  function formatOffsetMs(ms) {
    const rounded = Math.round(ms || 0);
    return (rounded > 0 ? '+' : '') + rounded + ' ms';
  }

  function readPlaybackQuality(video) {
    if (video && typeof video.getVideoPlaybackQuality === 'function') {
      const quality = video.getVideoPlaybackQuality();
      return {
        dropped: quality ? (quality.droppedVideoFrames || 0) : 0,
        total: quality ? (quality.totalVideoFrames || 0) : 0
      };
    }
    if (video && typeof video.webkitDroppedFrameCount === 'number') {
      return {
        dropped: video.webkitDroppedFrameCount || 0,
        total: video.webkitDecodedFrameCount || 0
      };
    }
    return { dropped: 0, total: 0 };
  }

  function activeSubtitleDetails(video, state, nowSec, getSubtitleDiagnostics) {
    if (state.burnSubtitle) {
      const burned = state.subtitleTracks.find(item => item.id === state.burnSubtitle);
      return {
        label: (burned ? burned.label : 'Embedded') + ' (burned in)',
        kind: 'burn-in',
        sourceCodec: burned && burned.codec ? String(burned.codec).toUpperCase() : 'Image',
        sourceKind: burned ? (burned.kind === 'external' ? 'external' : 'embedded') : 'embedded',
        renderer: 'burn-in',
        loading: false,
        error: '',
        cueCount: null,
        activeCues: 0,
        domActiveCues: 0,
        clockSec: nowSec,
        currentCue: null,
        nextCueStart: null
      };
    }
    if (!state.activeSubtitle || state.activeSubtitle === 'off') {
      return {
        label: 'Off',
        kind: '',
        sourceCodec: '',
        sourceKind: '',
        renderer: '',
        loading: false,
        error: '',
        cueCount: null,
        activeCues: 0,
        domActiveCues: 0,
        clockSec: null,
        currentCue: null,
        nextCueStart: null
      };
    }
    if (typeof getSubtitleDiagnostics === 'function') {
      const diag = getSubtitleDiagnostics(nowSec);
      if (diag) {
        return {
          label: diag.label,
          kind: diag.kind || '',
          sourceCodec: diag.sourceCodec || '',
          sourceKind: diag.sourceKind || '',
          renderer: diag.renderer || '',
          loading: !!diag.loading,
          error: diag.error || '',
          cueCount: diag.cueCount,
          activeCues: diag.currentCue ? 1 : 0,
          domActiveCues: diag.currentCue ? 1 : 0,
          clockSec: diag.clockSec,
          currentCue: diag.currentCue,
          nextCueStart: diag.nextCueStart
        };
      }
    }
    const chosen = state.subtitleTracks.find(item => item.id === state.activeSubtitle);
    return {
      label: chosen ? chosen.label : 'On',
      kind: '',
      sourceCodec: chosen && chosen.codec ? String(chosen.codec).toUpperCase() : '',
      sourceKind: chosen ? (chosen.kind === 'external' ? 'external' : 'embedded') : '',
      renderer: '',
      loading: false,
      error: '',
      cueCount: null,
      activeCues: 0,
      domActiveCues: 0,
      clockSec: Math.max(0, nowSec - (state.subtitleOffset || 0) / 1000),
      currentCue: null,
      nextCueStart: null
    };
  }

  function createPlayerStats(deps) {
    const { el, state, transport, $, displayTime, displayDuration, formatTime, showToast, getSubtitleDiagnostics } = deps;
    let enabled = false;
    let timer = null;

    const counters = {
      openAt: 0,
      planMs: null,
      startupMs: null,
      waitingCount: 0,
      lastWaitingAt: 0,
      stalledCount: 0,
      lastStalledAt: 0,
      lastError: '',
      prevDropped: 0,
      prevTotal: 0,
      recentDroppedPct: 0,
      recentFrames: 0
    };

    try {
      enabled = localStorage.getItem(STORAGE_KEY) === '1';
    } catch (err) {
      enabled = false;
    }

    function stopTimer() {
      if (timer) {
        clearInterval(timer);
        timer = null;
      }
    }

    function syncButtonLabel() {
      if (!el.btnStats) return;
      const hint = $('.popup-item-hint span', el.btnStats);
      if (hint) hint.textContent = enabled ? 'On' : 'Off';
      el.btnStats.setAttribute('aria-checked', enabled ? 'true' : 'false');
    }

    function syncVisibility() {
      const show = enabled && state.view === 'PLAYER';
      if (el.playerStats) el.playerStats.classList.toggle('hidden', !show);
      syncButtonLabel();
      if (show) {
        render();
        if (!timer) timer = setInterval(render, 1000);
      } else {
        stopTimer();
      }
    }

    function setOpen(next, silent) {
      enabled = !!next;
      try {
        localStorage.setItem(STORAGE_KEY, enabled ? '1' : '0');
      } catch (err) { /* private mode */ }
      syncVisibility();
      if (!silent && showToast) {
        showToast(enabled ? 'Playback stats on' : 'Playback stats off', 1500);
      }
    }

    function toggle() {
      setOpen(!enabled, false);
    }

    function reset() {
      counters.openAt = Date.now();
      counters.planMs = null;
      counters.startupMs = null;
      counters.waitingCount = 0;
      counters.lastWaitingAt = 0;
      counters.stalledCount = 0;
      counters.lastStalledAt = 0;
      counters.lastError = '';
      counters.prevDropped = 0;
      counters.prevTotal = 0;
      counters.recentDroppedPct = 0;
      counters.recentFrames = 0;
      if (enabled && state.view === 'PLAYER') render();
    }

    function markPlan(ms) {
      counters.planMs = Math.max(0, Math.round(ms));
    }

    function markStarted() {
      if (counters.startupMs === null && counters.openAt) {
        counters.startupMs = Math.max(0, Date.now() - counters.openAt);
      }
    }

    function markWaiting() {
      if (counters.startupMs !== null && !el.video.seeking) {
        counters.waitingCount += 1;
        counters.lastWaitingAt = Date.now();
      }
      if (enabled && state.view === 'PLAYER') render();
    }

    function markStalled() {
      if (!el.video.paused && !el.video.seeking) {
        counters.stalledCount += 1;
        counters.lastStalledAt = Date.now();
      }
      if (enabled && state.view === 'PLAYER') render();
    }

    function markError(message) {
      counters.lastError = message || 'Playback error';
      if (enabled && state.view === 'PLAYER') render();
    }

    function sampleRecentDrops(quality) {
      const deltaTotal = quality.total - counters.prevTotal;
      const deltaDropped = quality.dropped - counters.prevDropped;
      if (deltaTotal >= 30) {
        counters.recentFrames = deltaTotal;
        counters.recentDroppedPct = Math.max(0, (deltaDropped / deltaTotal) * 100);
        counters.prevTotal = quality.total;
        counters.prevDropped = quality.dropped;
      } else if (deltaTotal < 0) {
        counters.prevTotal = quality.total;
        counters.prevDropped = quality.dropped;
        counters.recentFrames = 0;
        counters.recentDroppedPct = 0;
      }
    }

    function diagnose(info) {
      const video = el.video;
      const plan = info.plan || {};
      const net = info.net;
      const now = Date.now();
      const transcoding = plan.video_action === 'encode' || plan.audio_action === 'encode';

      if (counters.lastError || (video && video.error)) {
        return {
          level: 'bad',
          label: 'Playback error',
          hint: counters.lastError || 'The browser media element reported an error.'
        };
      }

      if (video && video.paused) {
        if (state.autoplayBlocked) {
          return {
            level: 'warn',
            label: 'Paused (autoplay blocked)',
            hint: 'Browser blocked autoplay on refresh — click Play or press Space to start.'
          };
        }
        if (video.seeking || counters.startupMs === null) {
          return {
            level: 'warn',
            label: video.seeking ? 'Seeking…' : 'Starting…',
            hint: 'Waiting for the player to reach the requested position.'
          };
        }
        return {
          level: 'ok',
          label: 'Paused',
          hint: net.bufferAhead.toFixed(1) + 's buffered ahead.'
        };
      }

      if (counters.recentFrames >= 30 && counters.recentDroppedPct >= 3) {
        return {
          level: 'warn',
          label: 'Bottleneck: Browser / Decoder',
          hint: counters.recentDroppedPct.toFixed(1) + '% recent dropped frames — try lower Quality.'
        };
      }

      const recentWait = counters.lastWaitingAt && (now - counters.lastWaitingAt < RECENT_WINDOW_MS);
      const recentStall = counters.lastStalledAt && (now - counters.lastStalledAt < RECENT_WINDOW_MS);
      const recentReconnect = net.lastReconnectAt && (now - net.lastReconnectAt < RECENT_WINDOW_MS);
      const lowReady = video && video.readyState < 3;
      const activelyStruggling = !!(lowReady || recentWait || recentStall);

      if (counters.startupMs === null && lowReady) {
        return {
          level: 'warn',
          label: 'Starting…',
          hint: transcoding ? 'Waiting for the server to start transcoding.' : 'Loading initial stream data.'
        };
      }

      if (!activelyStruggling) {
        return {
          level: 'ok',
          label: 'Healthy',
          hint: 'Playing smoothly (' + net.bufferAhead.toFixed(1) + 's buffered ahead).'
        };
      }

      if (net.bufferAhead >= 4 && lowReady) {
        return {
          level: 'warn',
          label: 'Bottleneck: Browser / Decoder',
          hint: 'Buffer has ' + net.bufferAhead.toFixed(1) + 's ready, so the browser decoder is falling behind.'
        };
      }

      if (transcoding && (
        (net.streamTtfbMs !== null && net.streamTtfbMs > 1800) ||
        (net.bufferAhead < 1.5 && (counters.planMs === null || counters.planMs < 250))
      )) {
        return {
          level: 'warn',
          label: 'Bottleneck: Server / FFmpeg',
          hint: 'Server transcode is slower than realtime — try lower Quality or disable burn-in subtitles.'
        };
      }

      if (recentReconnect || net.bufferAhead < 1.5 ||
          (counters.planMs !== null && counters.planMs >= 400)) {
        return {
          level: 'warn',
          label: 'Bottleneck: Network / Connection',
          hint: 'Stream data is arriving slowly or reconnecting (' +
            (net.throughputBps ? formatRate(net.throughputBps) : net.bufferAhead.toFixed(1) + 's buf') + ').'
        };
      }

      return {
        level: 'warn',
        label: 'Buffering…',
        hint: 'Filling playback buffer (' + net.bufferAhead.toFixed(1) + 's ready).'
      };
    }

    function addRow(grid, name, value, tooltip) {
      const dt = document.createElement('dt');
      dt.textContent = name;
      const dd = document.createElement('dd');
      dd.className = 'stats-value';
      dd.textContent = value;
      dd.title = tooltip || value;
      grid.appendChild(dt);
      grid.appendChild(dd);
    }

    function render() {
      if (!el.playerStats || !el.statsGrid || !el.statsVerdict || !el.statsHint) return;
      const video = el.video;
      const plan = state.playback || {};
      const net = transport ? transport.getDiagnostics() : {
        phase: '', transitions: [],
        bytes: 0, throughputBps: 0, streamTtfbMs: null,
        reconnects: 0, lastReconnectAt: 0, stallChecks: 0, lastStallCheckAt: 0,
        queueDepth: 0, bufferAhead: 0, bufferedRange: null, bufferedRanges: [],
        lastDataAgeMs: null, lastFallback: '',
        hlsWarnCount: 0, hlsLastWarn: '',
        appliedOffset: null, timelineBias: 0, videoStartPts: null, audioStartPts: null, avDeltaMs: null
      };
      const quality = readPlaybackQuality(video);
      sampleRecentDrops(quality);

      const verdict = diagnose({ plan: plan, net: net });
      el.statsVerdict.textContent = verdict.label;
      el.statsVerdict.className = 'stats-verdict is-' + verdict.level;
      el.statsHint.textContent = verdict.hint;
      el.statsHint.title = verdict.hint;

      const grid = el.statsGrid;
      grid.replaceChildren();

      const delivery = state.transport === 'hls' ? 'HLS buffered'
        : state.transport === 'mse' ? 'MSE buffered'
        : state.transport === 'classic' ? 'Classic pipe' : 'Direct file';
      const modeLabel = plan.badge || plan.mode || 'Unknown';
      const stateParts = [];
      if (net.phase) stateParts.push(net.phase);
      stateParts.push(delivery);
      stateParts.push(modeLabel + (net.lastFallback ? ' [fallback]' : ''));
      addRow(grid, 'State', stateParts.join(' · '));

      const nowSec = displayTime();
      const rawTime = video && isFinite(video.currentTime) ? video.currentTime : 0;
      const totalSec = displayDuration();
      let posText = formatPreciseClock(nowSec, formatTime) + ' / ' + formatTime(totalSec);
      if (!plan.native_seek) {
        if (state.transport === 'classic') {
          posText += ' · el ' + formatPreciseClock(rawTime, formatTime) + ' + ' + formatTime(state.offset);
        } else if (net.appliedOffset !== null) {
          posText += ' · anchor ' + formatTime(net.appliedOffset);
        }
      }
      if (state.pendingSeek !== null) {
        posText += ' → ' + formatTime(state.pendingSeek);
      } else if (state.restartAt !== null) {
        posText += ' (restart ' + formatTime(state.restartAt) + ')';
      }
      addRow(grid, 'Position', posText);

      const vCodec = plan.video_codec || 'unknown';
      const vAct = plan.video_action === 'copy' ? 'copy' : 'encode';
      const vRes = video && video.videoWidth
        ? video.videoWidth + '×' + video.videoHeight
        : (plan.output_width ? plan.output_width + '×' + plan.output_height : '--');
      const vParts = [vCodec + ' → ' + vAct, vRes];
      if (net.videoStartPts !== null) {
        vParts.push('fMP4 v0 ' + formatOffsetMs(Math.round(net.videoStartPts * 1000)));
      } else if (!plan.native_seek && state.transport === 'classic') {
        vParts.push('el ' + formatPreciseClock(rawTime, formatTime));
      }
      addRow(grid, 'Video', vParts.join(' · '));

      const aCodec = plan.audio_codec || 'none';
      const aAct = plan.audio_action === 'copy' ? 'copy' : (plan.audio_codec ? 'encode' : 'none');
      const aParts = [aCodec + ' → ' + aAct];
      if (net.audioStartPts !== null) {
        aParts.push('fMP4 a0 ' + formatOffsetMs(Math.round(net.audioStartPts * 1000)));
      } else {
        aParts.push(state.transport === 'direct' ? 'direct' : 'pts n/a');
      }
      aParts.push('trim ' + formatOffsetMs(state.appliedAudioOffset));
      if (state.audioOffset !== state.appliedAudioOffset) {
        aParts.push('pending ' + formatOffsetMs(state.audioOffset));
      }
      addRow(grid, 'Audio', aParts.join(' · '));

      const range = net.bufferedRange;
      const rangeShift = plan.native_seek ? 0 : state.offset;
      const bufParts = [
        range
          ? formatTime(range.start + rangeShift) + '–' + formatTime(range.end + rangeShift) +
            ' (+' + net.bufferAhead.toFixed(1) + 's)'
          : '0.0s'
      ];
      if (net.bufferedRanges && net.bufferedRanges.length > 1) {
        bufParts.push(net.bufferedRanges.length + ' ranges');
      }
      addRow(grid, 'Buffer', bufParts.join(' · '));

      const subInfo = activeSubtitleDetails(video, state, nowSec, getSubtitleDiagnostics);
      let subText = subInfo.label;
      if (subInfo.sourceCodec) {
        subText += ' · ' + subInfo.sourceCodec + (subInfo.sourceKind ? ' (' + subInfo.sourceKind + ')' : '');
      }
      if (subInfo.renderer && subInfo.renderer !== 'burn-in') {
        subText += ' · ' + subInfo.renderer;
      }
      if (subInfo.kind && subInfo.kind !== 'burn-in') subText += ' [' + subInfo.kind + ']';
      if (state.burnSubtitle) {
        subText += ' · burn-in';
      } else if (subInfo.error) {
        subText += ' · error: ' + subInfo.error;
      } else if (subInfo.loading) {
        subText += ' · loading…';
      } else if (subInfo.clockSec !== null) {
        if (subInfo.cueCount !== null) subText += ' (' + subInfo.cueCount + ' cues)';
      }
      const subTooltip = subText + (
        subInfo.clockSec !== null && !state.burnSubtitle
          ? '\nLookup: ' + formatPreciseClock(subInfo.clockSec, formatTime) +
            ' (offset ' + formatOffsetMs(state.subtitleOffset) + ')' +
            (subInfo.currentCue
              ? '\nActive cue: ' + formatPreciseClock(subInfo.currentCue.start, formatTime) + '–' + formatPreciseClock(subInfo.currentCue.end, formatTime)
              : (subInfo.nextCueStart !== null ? '\nNext cue: ' + formatPreciseClock(subInfo.nextCueStart, formatTime) : ''))
          : ''
      );
      addRow(grid, 'Subtitles', subText, subTooltip);

      const syncParts = [];
      if (net.avDeltaMs !== null) syncParts.push('fMP4 V−A ' + formatOffsetMs(net.avDeltaMs));
      else syncParts.push('fMP4 V−A n/a');
      if (net.appliedOffset !== null && (state.transport === 'mse' || state.transport === 'hls')) {
        syncParts.push((state.transport === 'hls' ? 'HLS offset ' : 'MSE offset ') + formatTime(net.appliedOffset));
      }
      if (net.timelineBias) {
        syncParts.push('bias ' + formatOffsetMs(-Math.round(net.timelineBias * 1000)));
      }
      if (subInfo.clockSec !== null && !state.burnSubtitle) {
        syncParts.push('sub ' + formatOffsetMs(state.subtitleOffset));
      }
      addRow(grid, 'Sync', syncParts.join(' · '));

      const streamParts = [];
      if (net.throughputBps) streamParts.push(formatRate(net.throughputBps));
      if (net.bytes) streamParts.push(formatBytes(net.bytes));
      if (net.streamTtfbMs !== null) streamParts.push('TTFB ' + net.streamTtfbMs + 'ms');
      if (counters.planMs !== null) streamParts.push('plan ' + counters.planMs + 'ms');
      if (counters.startupMs !== null) streamParts.push('start ' + counters.startupMs + 'ms');
      addRow(grid, 'Stream', streamParts.length ? streamParts.join(' · ') : '--');

      const conn = navigator && navigator.connection;
      if (conn && (conn.effectiveType || conn.downlink)) {
        const parts = [];
        if (conn.effectiveType) parts.push(String(conn.effectiveType).toUpperCase());
        if (conn.downlink) parts.push(conn.downlink + ' Mbps');
        if (conn.rtt) parts.push(conn.rtt + 'ms RTT');
        addRow(grid, 'Link', parts.join(' · '));
      }

      const healthParts = [
        (quality.total ? quality.dropped + '/' + quality.total : '0') + ' drop',
        counters.waitingCount + ' rebuf',
        net.reconnects + ' reconn'
      ];
      if (net.hlsWarnCount > 0) healthParts.push(net.hlsWarnCount + ' warn');
      const healthTooltip = (READY_LABELS[video.readyState] || video.readyState) + ' · ' +
        (NET_LABELS[video.networkState] || video.networkState) +
        (net.hlsLastWarn ? '\nLast HLS warning: ' + net.hlsLastWarn : '') +
        (net.lastFallback ? '\nLast fallback: ' + net.lastFallback : '');
      addRow(grid, 'Health', healthParts.join(' · '), healthTooltip);

      if (Array.isArray(net.transitions) && net.transitions.length) {
        const recent = net.transitions.slice(-3).map(ev =>
          ev.to + (ev.reason ? ' (' + ev.reason + ')' : '')
        );
        const fullLog = net.transitions.map(ev =>
          new Date(ev.at).toISOString().slice(11, 19) + ' ' + ev.from + ' → ' + ev.to +
          (ev.transport ? ' [' + ev.transport + ']' : '') +
          (ev.reason ? ': ' + ev.reason : '')
        ).join('\n');
        addRow(grid, 'Events', recent.join(' → '), fullLog);
      }
    }

    return {
      isOpen: () => enabled,
      setOpen: setOpen,
      toggle: toggle,
      syncVisibility: syncVisibility,
      syncButtonLabel: syncButtonLabel,
      stopTimer: stopTimer,
      reset: reset,
      markPlan: markPlan,
      markStarted: markStarted,
      markWaiting: markWaiting,
      markStalled: markStalled,
      markError: markError
    };
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.createPlayerStats = createPlayerStats;
})();
