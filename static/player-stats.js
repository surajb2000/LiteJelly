/* Live playback diagnostics ("Stats") overlay to pinpoint whether
 * buffering or stutter comes from the browser decoder, server, or network.
 */
(function () {
  'use strict';

  const STORAGE_KEY = 'litejelly_stats';
  const READY_STATES = ['HAVE_NOTHING', 'HAVE_METADATA', 'HAVE_CURRENT', 'HAVE_FUTURE', 'HAVE_ENOUGH'];
  const NET_STATES = ['EMPTY', 'IDLE', 'LOADING', 'NO_SOURCE'];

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

  function createPlayerStats(deps) {
    const { el, state, transport, $, showToast } = deps;
    let enabled = false;
    let timer = null;

    const counters = {
      openAt: 0,
      planMs: null,
      startupMs: null,
      waitingCount: 0,
      stalledCount: 0,
      lastError: ''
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
      counters.stalledCount = 0;
      counters.lastError = '';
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
      }
      if (enabled && state.view === 'PLAYER') render();
    }

    function markStalled() {
      if (!el.video.paused && !el.video.seeking) {
        counters.stalledCount += 1;
      }
      if (enabled && state.view === 'PLAYER') render();
    }

    function markError(message) {
      counters.lastError = message || 'Playback error';
      if (enabled && state.view === 'PLAYER') render();
    }

    function diagnose(info) {
      const plan = info.plan || {};
      const net = info.net;
      const transcoding = plan.video_action === 'encode' || plan.audio_action === 'encode';

      if (counters.lastError || (el.video && el.video.error)) {
        return {
          level: 'bad',
          label: 'Playback error',
          hint: counters.lastError || 'The browser media element reported an error.'
        };
      }

      if (info.quality.total >= 60 && info.droppedPct >= 3) {
        return {
          level: 'warn',
          label: 'Bottleneck: Browser / Decoder',
          hint: info.droppedPct.toFixed(1) + '% dropped frames while buffered — try lower Quality or a lighter codec.'
        };
      }

      if (info.net.bufferAhead >= 4 && !el.video.paused && el.video.readyState <= 2 && counters.waitingCount > 0) {
        return {
          level: 'warn',
          label: 'Bottleneck: Browser / Decoder',
          hint: 'Buffer has ' + info.net.bufferAhead.toFixed(1) + 's queued, so the browser decoder is falling behind.'
        };
      }

      if (transcoding && (
        (net.streamTtfbMs !== null && net.streamTtfbMs > 1800) ||
        (counters.planMs !== null && counters.planMs > 1500) ||
        (net.bufferAhead < 1.5 && !el.video.paused && counters.startupMs !== null &&
         (counters.planMs === null || counters.planMs < 150))
      )) {
        return {
          level: 'warn',
          label: 'Bottleneck: Server / FFmpeg',
          hint: 'Server transcoding is struggling to keep ahead — lower Quality, disable Dialogue boost, or avoid burn-in subtitles.'
        };
      }

      if ((net.reconnects >= 1 || net.stallChecks >= 1 ||
           (counters.planMs !== null && counters.planMs >= 300) ||
           (!el.video.paused && net.bufferAhead < 1.5 && counters.waitingCount >= 1))) {
        return {
          level: 'warn',
          label: 'Bottleneck: Network / Connection',
          hint: 'Stream data is arriving slowly or dropping (' +
            (net.throughputBps ? formatRate(net.throughputBps) : 'low buffer') + ').'
        };
      }

      if (counters.startupMs === null || (!el.video.paused && el.video.readyState < 3)) {
        return {
          level: 'warn',
          label: 'Buffering…',
          hint: transcoding ? 'Waiting for server transcode chunks.' : 'Waiting for initial stream bytes.'
        };
      }

      return {
        level: 'ok',
        label: 'Healthy',
        hint: 'Smooth playback (' + net.bufferAhead.toFixed(1) + 's buffered ahead).'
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
        reconnects: 0, stallChecks: 0, queueDepth: 0,
        bufferAhead: 0, lastDataAgeMs: null, lastFallback: ''
      };
      const quality = readPlaybackQuality(video);
      const droppedPct = quality.total > 0 ? (quality.dropped / quality.total) * 100 : 0;

      const verdict = diagnose({ plan: plan, net: net, quality: quality, droppedPct: droppedPct });
      el.statsVerdict.textContent = verdict.label;
      el.statsVerdict.className = 'stats-verdict is-' + verdict.level;
      el.statsHint.textContent = verdict.hint;

      const grid = el.statsGrid;
      grid.replaceChildren();

      const delivery = state.transport === 'mse' ? 'MSE buffered'
        : state.transport === 'classic' ? 'Classic pipe' : 'Direct file';
      addRow(grid, 'Transport', delivery + (net.lastFallback ? ' (fallback)' : ''));

      const vAct = plan.video_action === 'copy' ? 'copy' : 'encode';
      const aAct = plan.audio_action === 'copy' ? 'copy' : (plan.audio_codec ? 'encode' : 'none');
      addRow(grid, 'Pipeline', 'Video ' + vAct + ' · Audio ' + aAct);

      const res = video && video.videoWidth
        ? video.videoWidth + '×' + video.videoHeight
        : (plan.output_width ? plan.output_width + '×' + plan.output_height : '--');
      addRow(grid, 'Resolution', res + ' (' + (state.quality || 'auto') + ')');

      const latencyBits = [];
      if (counters.planMs !== null) latencyBits.push('API ' + counters.planMs + ' ms');
      if (net.streamTtfbMs !== null) latencyBits.push('TTFB ' + net.streamTtfbMs + ' ms');
      if (counters.startupMs !== null) latencyBits.push('Start ' + counters.startupMs + ' ms');
      addRow(grid, 'Latency', latencyBits.length ? latencyBits.join(' · ') : '--');

      const netBits = [net.bufferAhead.toFixed(1) + 's buf'];
      if (net.throughputBps) netBits.push(formatRate(net.throughputBps));
      if (net.bytes) netBits.push(formatBytes(net.bytes));
      addRow(grid, 'Stream', netBits.join(' · '));

      const conn = navigator && navigator.connection;
      if (conn && (conn.effectiveType || conn.downlink)) {
        const parts = [];
        if (conn.effectiveType) parts.push(String(conn.effectiveType).toUpperCase());
        if (conn.downlink) parts.push(conn.downlink + ' Mbps');
        if (conn.rtt) parts.push(conn.rtt + ' ms RTT');
        addRow(grid, 'Link', parts.join(' · '));
      }

      addRow(grid, 'Frames', quality.total
        ? quality.dropped + '/' + quality.total + ' dropped (' + droppedPct.toFixed(1) + '%)'
        : '--');

      const rState = READY_STATES[video.readyState] || String(video.readyState);
      const nState = NET_STATES[video.networkState] || String(video.networkState);
      addRow(grid, 'Element', rState + ' · ' + nState);

      addRow(grid, 'Stalls', counters.waitingCount + ' wait · ' +
        counters.stalledCount + ' stall · ' + net.reconnects + ' reconn');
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
