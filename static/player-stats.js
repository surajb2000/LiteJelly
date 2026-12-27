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

    function addRow(grid, name, value) {
      const dt = document.createElement('dt');
      dt.textContent = name;
      const dd = document.createElement('dd');
      dd.textContent = value;
      grid.appendChild(dt);
      grid.appendChild(dd);
    }

    function render() {
      if (!el.playerStats || !el.statsGrid || !el.statsVerdict || !el.statsHint) return;
      const video = el.video;
      const plan = state.playback || {};
      const net = transport ? transport.getDiagnostics() : {
        bytes: 0, throughputBps: 0, streamTtfbMs: null,
        reconnects: 0, lastReconnectAt: 0, stallChecks: 0, lastStallCheckAt: 0,
        queueDepth: 0, bufferAhead: 0, bufferedRange: null, bufferedRanges: [],
        lastDataAgeMs: null, lastFallback: '',
        hlsWarnCount: 0, hlsLastWarn: '',
        appliedOffset: null, videoStartPts: null, audioStartPts: null, avDeltaMs: null
      };
      const quality = readPlaybackQuality(video);
      sampleRecentDrops(quality);

      const verdict = diagnose({ plan: plan, net: net });
      el.statsVerdict.textContent = verdict.label;
      el.statsVerdict.className = 'stats-verdict is-' + verdict.level;
      el.statsHint.textContent = verdict.hint;

      const grid = el.statsGrid;
      grid.replaceChildren();

      const nowSec = displayTime();
      const rawTime = video && isFinite(video.currentTime) ? video.currentTime : 0;
      const totalSec = displayDuration();
      let posText = formatPreciseClock(nowSec, formatTime) + ' / ' + formatTime(totalSec);
      if (!plan.native_seek) {
        if (state.transport === 'classic') {
          posText += ' (el ' + formatPreciseClock(rawTime, formatTime) +
            ' + offset ' + formatTime(state.offset) + ')';
        } else if (net.appliedOffset !== null) {
          posText += ' (anchor ' + formatTime(net.appliedOffset) + ')';
        }
      }
      if (state.pendingSeek !== null) {
        posText += ' -> seeking ' + formatTime(state.pendingSeek);
      } else if (state.restartAt !== null) {
        posText += ' (restarting @ ' + formatTime(state.restartAt) + ')';
      }
      addRow(grid, 'Position', posText);

      const vAct = plan.video_action === 'copy' ? 'copy' : 'encode';
      const vRes = video && video.videoWidth
        ? video.videoWidth + '×' + video.videoHeight
        : (plan.output_width ? plan.output_width + '×' + plan.output_height : '--');
      const range = net.bufferedRange;
      const rangeShift = plan.native_seek ? 0 : state.offset;
      let bufText = range
        ? 'buf ' + formatTime(range.start + rangeShift) + '–' +
          formatTime(range.end + rangeShift) +
          ' (+' + net.bufferAhead.toFixed(1) + 's)'
        : '0.0s buffered';
      if (net.bufferedRanges && net.bufferedRanges.length > 1) {
        bufText += ' [' + net.bufferedRanges.length + ' ranges]';
      }
      let videoText = vRes + ' · ' + vAct + ' · ' + bufText;
      if (net.videoStartPts !== null) {
        videoText += ' · fMP4 v0 ' + formatOffsetMs(Math.round(net.videoStartPts * 1000));
      } else if (!plan.native_seek && state.transport === 'classic') {
        videoText += ' · el ' + formatPreciseClock(rawTime, formatTime);
      }
      addRow(grid, 'Video', videoText);

      const aCodec = plan.audio_codec || 'none';
      const aAct = plan.audio_action === 'copy' ? 'copy' : (plan.audio_codec ? 'encode' : 'none');
      let audioText = aCodec + ' (' + aAct + ')';
      if (net.audioStartPts !== null) {
        audioText += ' · fMP4 a0 ' + formatOffsetMs(Math.round(net.audioStartPts * 1000));
      } else {
        audioText += ' · pts unmeasured (' + (state.transport === 'direct' ? 'direct' : 'classic') + ')';
      }
      audioText += ' · trim ' + formatOffsetMs(state.appliedAudioOffset);
      if (state.audioOffset !== state.appliedAudioOffset) {
        audioText += ' [pending ' + formatOffsetMs(state.audioOffset) + ']';
      }
      addRow(grid, 'Audio', audioText);

      const subInfo = activeSubtitleDetails(video, state, nowSec, getSubtitleDiagnostics);
      let subText = subInfo.label;
      if (subInfo.kind) subText += ' [' + subInfo.kind + ']';
      if (state.burnSubtitle) {
        subText += ' · burned @ ' + formatPreciseClock(nowSec, formatTime);
      } else if (subInfo.error) {
        subText += ' · error: ' + subInfo.error;
      } else if (subInfo.loading) {
        subText += ' · loading…';
      } else if (subInfo.clockSec !== null) {
        subText += ' · lookup ' + formatPreciseClock(subInfo.clockSec, formatTime) +
          ' (' + formatOffsetMs(state.subtitleOffset) + ')';
        if (subInfo.currentCue) {
          subText += ' · cue ' + formatPreciseClock(subInfo.currentCue.start, formatTime) +
            '–' + formatPreciseClock(subInfo.currentCue.end, formatTime);
        } else if (subInfo.nextCueStart !== null) {
          subText += ' · next ' + formatPreciseClock(subInfo.nextCueStart, formatTime);
        }
        if (subInfo.cueCount !== null) subText += ' (' + subInfo.cueCount + ' cues)';
      }
      addRow(grid, 'Subtitles', subText);

      const syncParts = [];
      if (net.avDeltaMs !== null) syncParts.push('fMP4 V−A ' + formatOffsetMs(net.avDeltaMs));
      else syncParts.push('fMP4 V−A unmeasured');
      if (net.appliedOffset !== null && (state.transport === 'mse' || state.transport === 'hls')) {
        syncParts.push((state.transport === 'hls' ? 'HLS offset ' : 'MSE offset ') + formatTime(net.appliedOffset));
      }
      if (net.timelineBias) {
        syncParts.push('bias ' + formatOffsetMs(-Math.round(net.timelineBias * 1000)));
      }
      if (subInfo.clockSec !== null && !state.burnSubtitle) {
        syncParts.push('sub offset ' + formatOffsetMs(state.subtitleOffset));
      }
      addRow(grid, 'Sync', syncParts.join(' · '));

      const delivery = state.transport === 'hls' ? 'HLS buffered'
        : state.transport === 'mse' ? 'MSE buffered'
        : state.transport === 'classic' ? 'Classic pipe' : 'Direct file';
      const streamBits = [delivery + (net.lastFallback ? ' (fallback)' : '')];
      if (net.throughputBps) streamBits.push(formatRate(net.throughputBps));
      if (net.bytes) streamBits.push(formatBytes(net.bytes));
      addRow(grid, 'Stream', streamBits.join(' · '));

      const timingBits = [];
      if (counters.planMs !== null) timingBits.push('Plan request ' + counters.planMs + ' ms');
      if (net.streamTtfbMs !== null) timingBits.push('First chunk ' + net.streamTtfbMs + ' ms');
      if (counters.startupMs !== null) timingBits.push('Start ' + counters.startupMs + ' ms');
      addRow(grid, 'Response', timingBits.length ? timingBits.join(' · ') : '--');

      const conn = navigator && navigator.connection;
      if (conn && (conn.effectiveType || conn.downlink)) {
        const parts = [];
        if (conn.effectiveType) parts.push(String(conn.effectiveType).toUpperCase());
        if (conn.downlink) parts.push(conn.downlink + ' Mbps');
        if (conn.rtt) parts.push(conn.rtt + ' ms RTT');
        addRow(grid, 'Link', parts.join(' · '));
      }

      const rState = READY_LABELS[video.readyState] || String(video.readyState);
      const nState = NET_LABELS[video.networkState] || String(video.networkState);
      addRow(grid, 'Player', rState + ' · ' + nState);

      const droppedTotal = quality.total
        ? quality.dropped + '/' + quality.total + ' dropped'
        : '0 dropped';
      let stabilityText = droppedTotal + ' · ' + counters.waitingCount + ' rebuffers · ' +
        net.reconnects + ' reconnects';
      if (net.hlsWarnCount > 0) {
        stabilityText += ' · ' + net.hlsWarnCount + ' HLS warn' +
          (net.hlsLastWarn ? ' (' + net.hlsLastWarn + ')' : '');
      }
      addRow(grid, 'Stability', stabilityText);

      if (Array.isArray(net.transitions) && net.transitions.length) {
        const recent = net.transitions.slice(-3).map(ev =>
          ev.to + (ev.reason ? ' (' + ev.reason + ')' : '')
        );
        addRow(grid, 'Events', recent.join(' → '));
        const rows = grid.querySelectorAll('.stats-value');
        const lastRow = rows[rows.length - 1];
        if (lastRow) {
          lastRow.title = net.transitions.map(ev =>
            new Date(ev.at).toISOString().slice(11, 19) + ' ' + ev.from + ' → ' + ev.to +
            (ev.transport ? ' [' + ev.transport + ']' : '') +
            (ev.reason ? ': ' + ev.reason : '')
          ).join('\n');
        }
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
