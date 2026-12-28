/* Subtitle cue rendering, track retries, per-series track preferences,
 * local sidecar uploads, and OpenSubtitles search inside the player.
 */
(function () {
  'use strict';

  const SUBTITLE_RETRIES = [2000, 6000, 15000];
  const JASSUB_FONT_WAIT_MS = 2500;
  const TRACK_PREF_KEY = 'litejelly_tracks';
  const TRACK_PREF_LIMIT = 60;
  const DEFAULT_SUBTITLE_LANGUAGE = 'en';
  const MAX_SUBTITLE_UPLOAD = 2 * 1024 * 1024;
  const VTT_COLORS = {
    white: '#ffffff', yellow: '#facc15', cyan: '#22d3ee', lime: '#4ade80',
    green: '#4ade80', red: '#f87171', magenta: '#e879f9', blue: '#60a5fa',
    black: '#000000'
  };

  function safeSubtitleColor(raw) {
    const val = String(raw || '').trim().toLowerCase();
    if (!val) return '';
    if (Object.prototype.hasOwnProperty.call(VTT_COLORS, val)) return VTT_COLORS[val];
    if (/^#([0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})$/.test(val)) return val;
    return '';
  }

  function parseVttStyleMap(blocks) {
    const styles = Object.create(null);
    for (let i = 0; i < blocks.length; i++) {
      const text = blocks[i].trim();
      if (text.indexOf('STYLE') !== 0) continue;
      const body = text.slice(5);
      const ruleRe = /::cue\(\.([a-zA-Z0-9_-]+)\)\s*\{([^}]*)\}/g;
      let m;
      while ((m = ruleRe.exec(body)) !== null) {
        const cls = m[1].toLowerCase();
        const decls = m[2];
        const colorM = decls.match(/(?:^|;)\s*color\s*:\s*([^;]+)/i);
        const bgM = decls.match(/(?:^|;)\s*background(?:-color)?\s*:\s*([^;]+)/i);
        const color = colorM ? safeSubtitleColor(colorM[1]) : '';
        const bg = bgM ? safeSubtitleColor(bgM[1]) : '';
        if (color || bg) styles[cls] = { color: color, bg: bg };
      }
    }
    return styles;
  }

  function parseVttRegions(blocks) {
    const regions = Object.create(null);
    for (let i = 0; i < blocks.length; i++) {
      const text = blocks[i].trim();
      if (text.indexOf('REGION') !== 0) continue;
      const idM = text.match(/(?:^|\n)\s*id:([^\s]+)/i);
      if (!idM) continue;
      const vpM = text.match(/(?:^|\n)\s*viewportanchor:(\d+(?:\.\d+)?)%,(\d+(?:\.\d+)?)%/i);
      if (vpM) {
        regions[idM[1]] = [
          Math.max(0, Math.min(100, parseFloat(vpM[1]))),
          Math.max(0, Math.min(100, parseFloat(vpM[2])))
        ];
      }
    }
    return regions;
  }

  function parseVttCueSettings(rawSettings, regions) {
    const out = { align: 2, pos: null };
    if (!rawSettings) return out;
    const tokens = rawSettings.trim().split(/\s+/);
    let col = 2; // 1=left, 2=center, 3=right
    let row = 0; // 0=bottom, 1=middle, 2=top
    let posPct = null;
    let linePct = null;
    let regionPos = null;
    for (let i = 0; i < tokens.length; i++) {
      const sep = tokens[i].indexOf(':');
      if (sep === -1) continue;
      const k = tokens[i].slice(0, sep).toLowerCase();
      const v = tokens[i].slice(sep + 1).toLowerCase();
      if (k === 'align') {
        if (v === 'start' || v === 'left') col = 1;
        else if (v === 'end' || v === 'right') col = 3;
        else col = 2;
      } else if (k === 'position') {
        const num = parseFloat(v.split(',')[0]);
        if (isFinite(num)) posPct = Math.max(0, Math.min(100, num));
      } else if (k === 'line') {
        const rawLine = v.split(',')[0];
        const num = parseFloat(rawLine);
        if (isFinite(num)) {
          if (rawLine.indexOf('%') !== -1) {
            linePct = Math.max(0, Math.min(100, num));
            if (linePct <= 25) row = 2;
            else if (linePct <= 65) row = 1;
            else row = 0;
          } else if (num >= 0 && num <= 5) {
            row = 2;
          } else if (num > 5) {
            row = 1;
          } else {
            row = 0;
          }
        }
      } else if (k === 'region' && regions) {
        const rawRegion = tokens[i].slice(sep + 1);
        if (regions[rawRegion]) regionPos = regions[rawRegion];
      }
    }
    if (linePct !== null && posPct !== null) {
      out.pos = [posPct, linePct];
    } else if (regionPos && linePct === null && posPct === null) {
      out.pos = regionPos;
    } else if (posPct !== null && (posPct <= 35 || posPct >= 65) && linePct === null && row === 0) {
      out.pos = [posPct, 88];
    }
    // Map (row, col) to ASS numpad alignment 1..9 so WebVTT/SRT reuse #subtitle-stage regions.
    out.align = row * 3 + col;
    return out;
  }
  const HTML_ENTITIES = {
    amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0',
    lrm: '\u200e', rlm: '\u200f'
  };

  function decodeVttEntities(text) {
    if (!text || text.indexOf('&') === -1) return text;
    return text.replace(/&(#x[0-9a-fA-F]+|#[0-9]+|[a-zA-Z]+);/g, (match, ent) => {
      if (ent[0] === '#') {
        const code = (ent[1] === 'x' || ent[1] === 'X')
          ? parseInt(ent.slice(2), 16)
          : parseInt(ent.slice(1), 10);
        if (isFinite(code) && code > 0 && code <= 0x10ffff) {
          return String.fromCodePoint ? String.fromCodePoint(code) : String.fromCharCode(code);
        }
        return match;
      }
      const key = ent.toLowerCase();
      return Object.prototype.hasOwnProperty.call(HTML_ENTITIES, key) ? HTML_ENTITIES[key] : match;
    });
  }

  function parseVttTimestamp(raw) {
    const match = String(raw || '').trim().match(/^(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})$/);
    if (!match) return null;
    const h = match[1] ? parseInt(match[1], 10) : 0;
    const m = parseInt(match[2], 10);
    const s = parseInt(match[3], 10);
    const msRaw = match[4];
    const ms = parseInt(msRaw + '000'.slice(msRaw.length), 10);
    if (!isFinite(h) || !isFinite(m) || !isFinite(s) || !isFinite(ms)) return null;
    return h * 3600 + m * 60 + s + ms / 1000;
  }

  function parseVttSpans(rawText, styleMap) {
    const spans = [];
    const stack = [];
    const source = String(rawText || '');
    const tokenRe = /<(\/?)([a-zA-Z0-9_.:-]+)(?:\s+([^>]*))?>|\n/g;
    let lastIndex = 0;

    function activeStyle() {
      const style = { i: false, b: false, u: false, s: false, color: '', bg: '' };
      for (let i = 0; i < stack.length; i++) {
        const entry = stack[i];
        if (entry.tag === 'i') style.i = true;
        else if (entry.tag === 'b') style.b = true;
        else if (entry.tag === 'u') style.u = true;
        else if (entry.tag === 's') style.s = true;
        if (entry.color) style.color = entry.color;
        if (entry.bg) style.bg = entry.bg;
      }
      return style;
    }

    function pushText(chunk) {
      if (!chunk) return;
      const decoded = decodeVttEntities(chunk);
      if (!decoded) return;
      const st = activeStyle();
      spans.push({ text: decoded, i: st.i, b: st.b, u: st.u, s: st.s, color: st.color, bg: st.bg });
    }

    let match;
    while ((match = tokenRe.exec(source)) !== null) {
      if (match.index > lastIndex) pushText(source.slice(lastIndex, match.index));
      lastIndex = tokenRe.lastIndex;
      if (match[0] === '\n') {
        spans.push({ br: true, text: '\n' });
        continue;
      }
      const closing = match[1] === '/';
      const rawTag = match[2] || '';
      const attrs = match[3] || '';
      // Skip karaoke timestamp tags like <00:01:02.000>.
      if (/^\d{2}:\d{2}/.test(rawTag)) continue;
      const parts = rawTag.split('.');
      const tag = parts[0].toLowerCase();
      if (tag === 'br') {
        spans.push({ br: true, text: '\n' });
        continue;
      }
      if (closing) {
        for (let k = stack.length - 1; k >= 0; k--) {
          if (stack[k].tag === tag) {
            stack.splice(k, 1);
            break;
          }
        }
        continue;
      }
      if (tag === 'i' || tag === 'b' || tag === 'u' || tag === 's') {
        stack.push({ tag: tag, color: '', bg: '' });
      } else if (tag === 'font') {
        const cm = attrs.match(/\bcolor\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>]+))/i);
        const col = cm ? safeSubtitleColor(cm[1] || cm[2] || cm[3]) : '';
        stack.push({ tag: tag, color: col, bg: '' });
      } else if (tag === 'c') {
        let color = '';
        let bg = '';
        for (let c = 1; c < parts.length; c++) {
          const name = parts[c].toLowerCase();
          if (name.indexOf('bg_') === 0) {
            const bgCol = safeSubtitleColor(name.slice(3));
            if (bgCol) bg = bgCol;
          } else {
            const fgCol = safeSubtitleColor(name);
            if (fgCol) color = fgCol;
            else if (styleMap && styleMap[name]) {
              if (styleMap[name].color) color = styleMap[name].color;
              if (styleMap[name].bg) bg = styleMap[name].bg;
            }
          }
        }
        stack.push({ tag: tag, color: color, bg: bg });
      }
      // Unknown tags (<v Speaker>, <lang en>, etc.) are stripped while preserving inner text.
    }
    if (lastIndex < source.length) pushText(source.slice(lastIndex));
    return spans;
  }

  function parseVttCues(rawText) {
    const cues = [];
    const normalized = String(rawText || '').replace(/^\uFEFF/, '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
    const blocks = normalized.split(/\n{2,}/);
    const styleMap = parseVttStyleMap(blocks);
    const regions = parseVttRegions(blocks);
    for (let i = 0; i < blocks.length; i++) {
      const block = blocks[i];
      if (!block || !block.trim()) continue;
      const lines = block.split('\n');
      const first = lines[0].trim();
      if (first.indexOf('WEBVTT') === 0 || first.indexOf('NOTE') === 0 ||
          first === 'STYLE' || first === 'REGION') {
        continue;
      }
      let timingIdx = 0;
      if (lines[0].indexOf('-->') === -1) {
        if (lines.length < 2 || lines[1].indexOf('-->') === -1) continue;
        timingIdx = 1;
      }
      const timingLine = lines[timingIdx];
      const arrow = timingLine.indexOf('-->');
      if (arrow === -1) continue;
      const start = parseVttTimestamp(timingLine.slice(0, arrow));
      const rightAll = timingLine.slice(arrow + 3).trim();
      const firstSpace = rightAll.search(/\s/);
      const rightPart = firstSpace === -1 ? rightAll : rightAll.slice(0, firstSpace);
      const rawSettings = firstSpace === -1 ? '' : rightAll.slice(firstSpace + 1);
      const end = parseVttTimestamp(rightPart);
      if (start === null || end === null || end <= start) continue;
      let bodyText = lines.slice(timingIdx + 1).join('\n').trim();
      if (!bodyText) continue;
      const placed = parseVttCueSettings(rawSettings, regions);
      // Support SRT/VTT {\an1}..{\an9} alignment overrides using the shared stage regions.
      const anMatch = bodyText.match(/\{\\an([1-9])\}/);
      if (anMatch) {
        placed.align = parseInt(anMatch[1], 10);
        bodyText = bodyText.replace(/\{\\an[1-9]\}/g, '').trim();
        if (!bodyText) continue;
      }
      const spans = parseVttSpans(bodyText, styleMap);
      let plain = '';
      for (let s = 0; s < spans.length; s++) plain += spans[s].text || '';
      cues.push({
        start: start,
        end: end,
        text: plain,
        spans: spans,
        align: placed.align,
        pos: placed.pos
      });
    }
    return cues;
  }

  function countAssDialogues(rawText) {
    if (!rawText) return 0;
    let count = 0;
    let idx = 0;
    while ((idx = rawText.indexOf('\nDialogue:', idx)) !== -1) {
      count += 1;
      idx += 10;
    }
    if (rawText.indexOf('Dialogue:') === 0) count += 1;
    return count;
  }

  const SUBTITLE_LANGUAGES = [
    ['en', 'English'], ['hi', 'Hindi'], ['es', 'Spanish'], ['fr', 'French'],
    ['de', 'German'], ['it', 'Italian'], ['pt', 'Portuguese'], ['ru', 'Russian'],
    ['ja', 'Japanese'], ['ko', 'Korean'], ['zh', 'Chinese'], ['ar', 'Arabic'],
    ['ta', 'Tamil'], ['te', 'Telugu'], ['bn', 'Bengali'], ['nl', 'Dutch']
  ];

  let jassubScriptPromise = null;

  function canUseJassub() {
    return typeof window.Worker === 'function' &&
      typeof window.WebAssembly === 'object' &&
      typeof window.OffscreenCanvas === 'function' &&
      typeof window.HTMLCanvasElement === 'function' &&
      !!(window.HTMLCanvasElement.prototype && window.HTMLCanvasElement.prototype.transferControlToOffscreen);
  }

  function loadJassubScript() {
    if (window.JASSUB) return Promise.resolve(window.JASSUB);
    if (jassubScriptPromise) return jassubScriptPromise;
    jassubScriptPromise = new Promise(function (resolve, reject) {
      const script = document.createElement('script');
      script.src = '/static/vendor/jassub/jassub.js';
      script.async = true;
      script.onload = () => {
        if (window.JASSUB) resolve(window.JASSUB);
        else {
          jassubScriptPromise = null;
          reject(new Error('JASSUB script did not export JASSUB'));
        }
      };
      script.onerror = () => {
        jassubScriptPromise = null;
        reject(new Error('Could not load JASSUB runtime'));
      };
      document.head.appendChild(script);
    });
    return jassubScriptPromise;
  }

  function trimLabel(text, limit) {
    const value = String(text || '');
    return value.length > limit
      ? value.slice(0, limit - 1).replace(/\s+$/, '') + '\u2026'
      : value;
  }

  function formatCount(value) {
    return value >= 1000 ? Math.round(value / 100) / 10 + 'k' : String(value);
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

  function readTrackPrefs() {
    try {
      const raw = localStorage.getItem(TRACK_PREF_KEY);
      const parsed = raw ? JSON.parse(raw) : null;
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch (err) {
      return {};
    }
  }

  function createSubtitles(deps) {
    const state = deps.state;
    const el = deps.el;
    const session = deps.session;
    const API = deps.api;
    const $$ = deps.$$;

    let rvfcId = null;
    let clockBound = false;
    // Single JS-owned store for all text subtitles (VTT, ASS JSON, and raw ASS for JASSUB).
    // Keeping cues out of <video><track> prevents video.load() and transport fallbacks from wiping them.
    const trackStore = Object.create(null);
    const trackErrors = Object.create(null);
    const trackLoading = Object.create(null);
    const jassubState = {
      failed: false,
      instance: null,
      ready: false,
      loading: false,
      canvas: null,
      activeTrackId: '',
      fontsPromise: null,
      fonts: [],
      lastAt: null,
      videoId: ''
    };
    const cueIndexCache = typeof WeakMap === 'function' ? new WeakMap() : null;

    function store(key, value) {
      try {
        localStorage.setItem(key, value);
      } catch (err) { /* storage unavailable */ }
    }

    function isAssTrack(track) {
      if (!track) return false;
      if (track.is_ass) return true;
      const fmt = String(track.codec || track.format || '').toLowerCase();
      return fmt === 'ass' || fmt === 'ssa';
    }

    function clearStageDom() {
      if (!el.subtitleStage) return;
      const children = el.subtitleStage.children;
      for (let i = children.length - 1; i >= 0; i--) {
        if (children[i] !== jassubState.canvas) {
          children[i].remove();
        }
      }
    }

    function destroyJassub() {
      const inst = jassubState.instance;
      jassubState.instance = null;
      jassubState.ready = false;
      jassubState.loading = false;
      jassubState.activeTrackId = '';
      jassubState.lastAt = null;
      if (inst && typeof inst.destroy === 'function') {
        try { inst.destroy(); } catch (err) { /* ignore */ }
      }
      if (jassubState.canvas && jassubState.canvas.parentNode) {
        jassubState.canvas.parentNode.removeChild(jassubState.canvas);
      }
      jassubState.canvas = null;
    }

    function fetchJassubFonts(plan) {
      if (!plan || !API.subtitleFonts) return Promise.resolve([]);
      if (jassubState.fontsPromise && jassubState.videoId === plan.id) {
        return jassubState.fontsPromise;
      }
      jassubState.videoId = plan.id;
      const gen = session.generation;
      const origin = window.location.origin || (window.location.protocol + '//' + window.location.host);
      jassubState.fontsPromise = fetch(API.subtitleFonts + '?id=' + encodeURIComponent(plan.id), {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' }
      })
        .then(res => (res.ok ? res.json() : null))
        .then(data => {
          if (!session.active || session.generation !== gen || !data || !Array.isArray(data.fonts)) {
            return [];
          }
          jassubState.fonts = data.fonts
            .map(item => (item && item.url ? origin + item.url : ''))
            .filter(Boolean);
          return jassubState.fonts;
        })
        .catch(() => []);
      return jassubState.fontsPromise;
    }

    function fallbackAssToJson(plan) {
      jassubState.failed = true;
      destroyJassub();
      if (!plan) return;
      state.subtitleTracks.forEach(track => {
        if (!track.burn_in_only && isAssTrack(track)) {
          const entry = trackStore[track.id];
          if (!entry || entry.kind === 'jassub') {
            delete trackStore[track.id];
            addAssJsonTrack(plan, track, 0);
          }
        }
      });
    }

    function syncJassubCanvasVisibility() {
      if (!jassubState.canvas) return;
      const entry = state.activeSubtitle ? trackStore[state.activeSubtitle] : null;
      const on = !!(entry && !jassubState.failed && entry.kind === 'jassub' && entry.raw);
      jassubState.canvas.hidden = !on;
    }

    function finishOperation(operation, trackId) {
      if (trackId && trackLoading[trackId] === operation) {
        delete trackLoading[trackId];
      }
      if (!operation) return;
      operation.finished = true;
      if (session.operations && session.operations[operation.kind] === operation) {
        delete session.operations[operation.kind];
      }
    }

    function waitForJassubFonts(plan) {
      return Promise.race([
        fetchJassubFonts(plan),
        new Promise(resolve => { setTimeout(() => resolve([]), JASSUB_FONT_WAIT_MS); })
      ]);
    }

    function rawAssFor(trackId) {
      const entry = trackId ? trackStore[trackId] : null;
      return (entry && entry.kind === 'jassub' && entry.raw) ? entry.raw : '';
    }

    function activateJassubTrack(trackId, rawText) {
      if (jassubState.failed || !el.subtitleStage || !rawText) return;
      const gen = session.generation;
      if (jassubState.instance && jassubState.ready) {
        syncJassubCanvasVisibility();
        if (jassubState.activeTrackId !== trackId) {
          jassubState.activeTrackId = trackId;
          jassubState.lastAt = null;
          try {
            jassubState.instance.renderer.setTrack(rawText);
          } catch (err) {
            fallbackAssToJson(state.playback);
            return;
          }
        }
        try { jassubState.instance.resize(true); } catch (err) { /* ignore */ }
        renderSubtitleFrame(undefined, true);
        return;
      }
      if (jassubState.loading) return;
      jassubState.loading = true;
      const plan = state.playback;
      Promise.all([loadJassubScript(), waitForJassubFonts(plan)])
        .then(results => {
          const JassubCtor = window.JASSUB || (results && results[0]);
          const fontUrls = (results && results[1]) || [];
          if (!session.active || session.generation !== gen || jassubState.failed || !JassubCtor) {
            if (session.generation === gen) jassubState.loading = false;
            return null;
          }
          const latestForActive = rawAssFor(state.activeSubtitle);
          const activeRaw = latestForActive || rawText;
          const activeId = latestForActive ? state.activeSubtitle : trackId;
          if (!el.subtitleStage) {
            jassubState.loading = false;
            return null;
          }
          if (!jassubState.canvas) {
            const canvas = document.createElement('canvas');
            canvas.className = 'jassub-canvas';
            el.subtitleStage.appendChild(canvas);
            jassubState.canvas = canvas;
          }
          const origin = window.location.origin || (window.location.protocol + '//' + window.location.host);
          const base = origin + '/static/vendor/jassub/';
          const inst = new window.JASSUB({
            canvas: jassubState.canvas,
            subContent: activeRaw,
            fonts: fontUrls,
            workerUrl: base + 'jassub-worker.js',
            wasmUrl: base + 'jassub-worker.wasm',
            modernWasmUrl: base + 'jassub-worker-modern.wasm',
            wasmWorkerUrl: base + 'jassub-worker-legacy.js',
            modernWasmWorkerUrl: base + 'jassub-worker-modern.js',
            availableFonts: { 'liberation sans': base + 'default.woff2' },
            defaultFont: 'liberation sans',
            queryFonts: 'local'
          });
          jassubState.instance = inst;
          jassubState.activeTrackId = activeId;
          jassubState.loading = false;
          return inst.ready.then(() => {
            if (!session.active || session.generation !== gen || jassubState.instance !== inst) {
              return;
            }
            jassubState.ready = true;
            const latestRaw = rawAssFor(state.activeSubtitle);
            if (latestRaw && state.activeSubtitle !== jassubState.activeTrackId) {
              jassubState.activeTrackId = state.activeSubtitle;
              inst.renderer.setTrack(latestRaw);
            }
            syncJassubCanvasVisibility();
            try { inst.resize(true); } catch (err) { /* ignore */ }
            renderSubtitleFrame(undefined, true);
          }).catch(() => {
            if (session.active && session.generation === gen && jassubState.instance === inst) {
              fallbackAssToJson(state.playback);
            }
          });
        })
        .catch(() => {
          jassubState.loading = false;
          if (session.active && session.generation === gen) {
            fallbackAssToJson(state.playback);
          }
        });
    }

    function renderJassubFrame(at, forceRepaint) {
      if (!jassubState.instance || !jassubState.ready) return;
      if (!forceRepaint && jassubState.lastAt === at) return;
      jassubState.lastAt = at;
      const w = el.video.videoWidth || 1920;
      const h = el.video.videoHeight || 1080;
      try {
        jassubState.instance.manualRender({
          mediaTime: at,
          width: w,
          height: h,
          expectedDisplayTime: 0
        }, !!forceRepaint);
      } catch (err) { /* ignore transient render race */ }
    }

    function clearSubtitleTracks() {
      Object.keys(session.operations).forEach(kind => {
        if (kind.indexOf('subtitle:') === 0) session.cancel(kind);
      });
      $$('track', el.video).forEach(track => track.remove());
      Object.keys(trackStore).forEach(key => { delete trackStore[key]; });
      Object.keys(trackErrors).forEach(key => { delete trackErrors[key]; });
      Object.keys(trackLoading).forEach(key => { delete trackLoading[key]; });
      jassubState.fontsPromise = null;
      jassubState.fonts = [];
      jassubState.failed = false;
      jassubState.videoId = '';
      destroyJassub();
      state.subtitleSignature = null;
      state.lastCueKey = null;
      el.subtitleLayer.replaceChildren();
      if (el.subtitleStage) el.subtitleStage.replaceChildren();
    }

    function stopSubtitleTicker() {
      clearInterval(state.subtitleTimer);
      state.subtitleTimer = null;
      if (rvfcId !== null && typeof el.video.cancelVideoFrameCallback === 'function') {
        try { el.video.cancelVideoFrameCallback(rvfcId); } catch (err) { /* ignore */ }
      }
      rvfcId = null;
      if (clockBound) {
        el.video.removeEventListener('timeupdate', onMediaClockEvent);
        el.video.removeEventListener('seeked', onMediaRealign);
        el.video.removeEventListener('playing', onMediaRealign);
        el.video.removeEventListener('ratechange', onMediaClockEvent);
        clockBound = false;
      }
    }

    function placeSubtitleLayer() {
      const video = el.video;
      const box = video.getBoundingClientRect();
      if (!box.height) return;
      let inset = 0;
      let sideInset = 0;
      let pictureWidth = box.width;
      let pictureHeight = box.height;
      if (state.aspect === 'contain' && video.videoWidth && video.videoHeight) {
        const scale = Math.min(box.width / video.videoWidth, box.height / video.videoHeight);
        pictureWidth = video.videoWidth * scale;
        pictureHeight = video.videoHeight * scale;
        sideInset = Math.max(0, (box.width - pictureWidth) / 2);
        inset = Math.max(0, (box.height - pictureHeight) / 2);
      }
      const rest = inset + pictureHeight * 0.08;
      const raised = Math.max(box.height * 0.2, rest);
      el.subtitleLayer.style.setProperty('--subtitle-rest', Math.round(rest) + 'px');
      el.subtitleLayer.style.setProperty('--subtitle-raised', Math.round(raised) + 'px');
      if (el.subtitleStage) {
        el.subtitleStage.style.left = Math.round(sideInset) + 'px';
        el.subtitleStage.style.top = Math.round(inset) + 'px';
        el.subtitleStage.style.width = Math.round(pictureWidth) + 'px';
        el.subtitleStage.style.height = Math.round(pictureHeight) + 'px';
      }
      if (jassubState.instance && jassubState.ready) {
        try { jassubState.instance.resize(true); } catch (err) { /* ignore */ }
      }
    }

    function subtitleSignature(plan) {
      return plan.id + '\u0001' + state.subtitleTracks.map(track => track.id).join(',');
    }

    function buildCueIndex(cues, isAss) {
      const items = [];
      for (let i = 0; i < cues.length; i++) {
        const cue = cues[i];
        items.push({
          cue: cue,
          start: isAss ? cue.start : cue.startTime,
          end: isAss ? cue.end : cue.endTime
        });
      }
      items.sort((a, b) => a.start - b.start);
      const maxEnd = new Array(items.length);
      let runningMax = 0;
      for (let i = 0; i < items.length; i++) {
        if (items[i].end > runningMax) runningMax = items[i].end;
        maxEnd[i] = runningMax;
      }
      return { items: items, maxEnd: maxEnd };
    }

    function getCueIndex(cues, isAss) {
      if (cueIndexCache) {
        const cached = cueIndexCache.get(cues);
        if (cached && cached.length === cues.length) return cached.index;
      }
      const index = buildCueIndex(cues, isAss);
      if (cueIndexCache && typeof cues === 'object' && cues !== null) {
        cueIndexCache.set(cues, { length: cues.length, index: index });
      }
      return index;
    }

    function cuesAt(cues, at, isAss) {
      if (!cues || !cues.length) return [];
      const indexed = getCueIndex(cues, isAss);
      const items = indexed.items;
      const maxEnd = indexed.maxEnd;

      let low = 0;
      let high = items.length - 1;
      let pos = -1;
      while (low <= high) {
        const mid = (low + high) >> 1;
        if (items[mid].start <= at) {
          pos = mid;
          low = mid + 1;
        } else {
          high = mid - 1;
        }
      }
      const found = [];
      for (let i = pos; i >= 0; i--) {
        if (maxEnd[i] <= at) break;
        if (items[i].end > at) found.push(items[i].cue);
      }
      found.reverse();
      return found;
    }

    function paintSpanNode(span) {
      if (span.br) return document.createElement('br');
      let node = document.createTextNode(span.text || '');
      if (span.i) {
        const em = document.createElement('i');
        em.appendChild(node);
        node = em;
      }
      if (span.b) {
        const strong = document.createElement('b');
        strong.appendChild(node);
        node = strong;
      }
      if (span.u) {
        const u = document.createElement('u');
        u.appendChild(node);
        node = u;
      }
      if (span.s) {
        const s = document.createElement('s');
        s.appendChild(node);
        node = s;
      }
      if (span.color || span.bg) {
        const wrap = document.createElement('span');
        if (span.color) wrap.style.color = span.color;
        if (span.bg) {
          wrap.style.backgroundColor = span.bg;
          wrap.style.padding = '0 0.2em';
          wrap.style.borderRadius = '2px';
        }
        wrap.appendChild(node);
        node = wrap;
      }
      return node;
    }

    function buildCueNodeFromSpans(spans) {
      const line = document.createElement('div');
      line.className = 'subtitle-cue';
      for (let i = 0; i < spans.length; i++) {
        line.appendChild(paintSpanNode(spans[i]));
      }
      return line;
    }

    function paintCues(cues, isAss) {
      let key = isAss ? 'ass:' : 'vtt:';
      for (let i = 0; i < cues.length; i++) {
        const start = typeof cues[i].start === 'number' ? cues[i].start : cues[i].startTime;
        const align = cues[i].align || 2;
        const posKey = cues[i].pos ? cues[i].pos.join(',') : '';
        key += start + '\u0001' + align + '\u0001' + posKey + '\u0001' + cues[i].text + '\u0002';
      }
      if (key === state.lastCueKey) return;
      state.lastCueKey = key;

      const bottomFrag = document.createDocumentFragment();
      const stageFrag = el.subtitleStage ? document.createDocumentFragment() : null;
      const regions = {};

      for (let i = 0; i < cues.length; i++) {
        const cue = cues[i];
        let node;
        if (cue.spans && cue.spans.length) {
          node = buildCueNodeFromSpans(cue.spans);
        } else {
          node = document.createElement('div');
          node.className = 'subtitle-cue';
          if (typeof cue.getCueAsHTML === 'function') {
            node.appendChild(cue.getCueAsHTML());
          } else {
            node.textContent = cue.text;
          }
        }
        if (cue.pos && stageFrag) {
          node.classList.add('subtitle-cue-pos');
          node.style.left = cue.pos[0] + '%';
          node.style.top = cue.pos[1] + '%';
          stageFrag.appendChild(node);
        } else if (cue.align && cue.align !== 2 && stageFrag) {
          const regionKey = 'an-' + cue.align;
          if (!regions[regionKey]) {
            const box = document.createElement('div');
            box.className = 'subtitle-region ' + regionKey;
            regions[regionKey] = box;
            stageFrag.appendChild(box);
          }
          regions[regionKey].appendChild(node);
        } else {
          bottomFrag.appendChild(node);
        }
      }
      el.subtitleLayer.replaceChildren(bottomFrag);
      if (el.subtitleStage && stageFrag) {
        clearStageDom();
        el.subtitleStage.appendChild(stageFrag);
      }
    }

    function renderSubtitleFrame(mediaTime, forceRepaint) {
      const baseTime = (typeof mediaTime === 'number' && isFinite(mediaTime))
        ? mediaTime : deps.displayTime();
      const at = baseTime - state.subtitleOffset / 1000;
      const entry = state.activeSubtitle && state.activeSubtitle !== 'off'
        ? trackStore[state.activeSubtitle] : null;
      if (entry && entry.kind === 'jassub' && !jassubState.failed && entry.raw) {
        if (state.lastCueKey !== '') {
          state.lastCueKey = '';
          el.subtitleLayer.replaceChildren();
          clearStageDom();
        }
        renderJassubFrame(at, forceRepaint);
        return;
      }

      if (entry && entry.cues) {
        if (!entry.cues.length) {
          if (state.lastCueKey !== '') {
            state.lastCueKey = '';
            el.subtitleLayer.replaceChildren();
            clearStageDom();
          }
          return;
        }
        const isAss = entry.kind === 'ass-json';
        paintCues(cuesAt(entry.cues, at, true), isAss);
        return;
      }

      if (state.lastCueKey !== '') {
        state.lastCueKey = '';
        el.subtitleLayer.replaceChildren();
        clearStageDom();
      }
    }

    function realign(currentTime) {
      state.lastCueKey = null;
      renderSubtitleFrame(currentTime, true);
    }

    function onMediaClockEvent() {
      renderSubtitleFrame();
    }

    function onMediaRealign() {
      realign();
    }

    function scheduleVideoFrame() {
      if (!session.active || typeof el.video.requestVideoFrameCallback !== 'function') return;
      rvfcId = el.video.requestVideoFrameCallback((now, metadata) => {
        rvfcId = null;
        if (!session.active) return;
        const t = metadata && typeof metadata.mediaTime === 'number'
          ? (deps.frameTime ? deps.frameTime(metadata.mediaTime) : metadata.mediaTime)
          : undefined;
        renderSubtitleFrame(t);
        scheduleVideoFrame();
      });
    }

    function startSubtitleTicker() {
      if (!clockBound) {
        el.video.addEventListener('timeupdate', onMediaClockEvent);
        el.video.addEventListener('seeked', onMediaRealign);
        el.video.addEventListener('playing', onMediaRealign);
        el.video.addEventListener('ratechange', onMediaClockEvent);
        clockBound = true;
      }
      if (typeof el.video.requestVideoFrameCallback === 'function') {
        if (rvfcId === null) scheduleVideoFrame();
        return;
      }
      if (state.subtitleTimer) return;
      state.subtitleTimer = setInterval(renderSubtitleFrame, 80);
    }

    function applyActiveSubtitle() {
      const rawAss = rawAssFor(state.activeSubtitle);
      const usingJassub = !!(state.activeSubtitle && !jassubState.failed && rawAss);
      syncJassubCanvasVisibility();
      if (usingJassub) {
        activateJassubTrack(state.activeSubtitle, rawAss);
      } else if (jassubState.instance && jassubState.ready && jassubState.activeTrackId) {
        jassubState.activeTrackId = '';
        jassubState.lastAt = null;
        try { jassubState.instance.renderer.freeTrack(); } catch (err) { /* ignore */ }
      }
      state.lastCueKey = null;
      renderSubtitleFrame(undefined, true);
    }

    async function addSubtitleTrack(plan, track, attempt) {
      const operation = session.next('subtitle:' + track.id);
      trackLoading[track.id] = operation;
      delete trackErrors[track.id];
      const url = API.subtitle + '?id=' + encodeURIComponent(plan.id) +
        '&track=' + encodeURIComponent(track.id) +
        (attempt ? '&retry=' + attempt : '');
      try {
        const response = await fetch(url, {
          credentials: 'same-origin',
          headers: { Accept: 'text/vtt, text/plain;q=0.9, */*;q=0.5' },
          signal: operation.signal
        });
        if (!session.current(operation)) return;
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const text = await response.text();
        if (!session.current(operation)) return;
        const cues = parseVttCues(text);
        finishOperation(operation, track.id);
        trackStore[track.id] = { kind: 'vtt', cues: cues, loaded: true };
        applyActiveSubtitle();
      } catch (err) {
        if (!session.current(operation)) return;
        const signature = state.subtitleSignature;
        if (attempt >= SUBTITLE_RETRIES.length) {
          finishOperation(operation, track.id);
          trackErrors[track.id] = (err && err.message) ? err.message : 'Load failed';
          if (state.activeSubtitle === track.id) {
            deps.showToast('Could not load ' + track.label + ' subtitles', 4000);
          }
          return;
        }
        const retry = setTimeout(() => {
          if (!session.current(operation) || state.subtitleSignature !== signature) return;
          if (trackStore[track.id]) return;
          addSubtitleTrack(plan, track, attempt + 1);
        }, SUBTITLE_RETRIES[attempt]);
        operation.cleanups.push(() => clearTimeout(retry));
      }
    }

    async function addAssJsonTrack(plan, track, attempt) {
      const operation = session.next('subtitle:' + track.id);
      trackLoading[track.id] = operation;
      delete trackErrors[track.id];
      const url = API.subtitle + '?id=' + encodeURIComponent(plan.id) +
        '&track=' + encodeURIComponent(track.id) + '&format=json' +
        (attempt ? '&retry=' + attempt : '');
      try {
        const response = await fetch(url, {
          credentials: 'same-origin',
          headers: { Accept: 'application/json' },
          signal: operation.signal
        });
        if (!session.current(operation)) return;
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const data = await response.json();
        if (!session.current(operation)) return;
        if (data && Array.isArray(data.cues)) {
          finishOperation(operation, track.id);
          trackStore[track.id] = { kind: 'ass-json', cues: data.cues, loaded: true };
          applyActiveSubtitle();
          return;
        }
        throw new Error('Invalid ASS payload');
      } catch (err) {
        if (!session.current(operation)) return;
        const signature = state.subtitleSignature;
        if (attempt >= SUBTITLE_RETRIES.length) {
          finishOperation(operation, track.id);
          // Fall back to fetched WebVTT cues if structured JSON failed.
          addSubtitleTrack(plan, track, 0);
          return;
        }
        const retry = setTimeout(() => {
          if (!session.current(operation) || state.subtitleSignature !== signature) return;
          if (trackStore[track.id]) return;
          addAssJsonTrack(plan, track, attempt + 1);
        }, SUBTITLE_RETRIES[attempt]);
        operation.cleanups.push(() => clearTimeout(retry));
      }
    }

    async function addAssTrack(plan, track, attempt) {
      if (!canUseJassub() || jassubState.failed) {
        return addAssJsonTrack(plan, track, attempt);
      }
      const operation = session.next('subtitle:' + track.id);
      trackLoading[track.id] = operation;
      delete trackErrors[track.id];
      const url = API.subtitle + '?id=' + encodeURIComponent(plan.id) +
        '&track=' + encodeURIComponent(track.id) + '&format=ass' +
        (attempt ? '&retry=' + attempt : '');
      try {
        fetchJassubFonts(plan);
        const response = await fetch(url, {
          credentials: 'same-origin',
          headers: { Accept: 'text/plain' },
          signal: operation.signal
        });
        if (!session.current(operation)) return;
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const contentType = (response.headers && response.headers.get &&
          response.headers.get('content-type')) || '';
        const raw = await response.text();
        if (!session.current(operation)) return;
        if (contentType.indexOf('text/vtt') !== -1 ||
            (raw && raw.replace(/^\uFEFF/, '').trimStart().indexOf('WEBVTT') === 0)) {
          // Reuse this already-downloaded WebVTT payload without an extra request.
          const cues = parseVttCues(raw);
          finishOperation(operation, track.id);
          trackStore[track.id] = { kind: 'vtt', cues: cues, loaded: true };
          applyActiveSubtitle();
          return;
        }
        if (raw && (raw.indexOf('[Events]') !== -1 || raw.indexOf('Dialogue:') !== -1)) {
          finishOperation(operation, track.id);
          trackStore[track.id] = {
            kind: 'jassub',
            raw: raw,
            dialogueCount: countAssDialogues(raw),
            loaded: true
          };
          applyActiveSubtitle();
          return;
        }
        throw new Error('Invalid raw ASS payload');
      } catch (err) {
        if (!session.current(operation)) return;
        const signature = state.subtitleSignature;
        if (attempt >= SUBTITLE_RETRIES.length) {
          finishOperation(operation, track.id);
          addAssJsonTrack(plan, track, 0);
          return;
        }
        const retry = setTimeout(() => {
          if (!session.current(operation) || state.subtitleSignature !== signature) return;
          if (trackStore[track.id]) return;
          addAssTrack(plan, track, attempt + 1);
        }, SUBTITLE_RETRIES[attempt]);
        operation.cleanups.push(() => clearTimeout(retry));
      }
    }

    function attachSubtitleTracks(force) {
      const plan = state.playback;
      if (!plan) return;

      if (state.subtitleSignature === subtitleSignature(plan)) {
        const activeId = state.activeSubtitle;
        const activeMeta = activeId && activeId !== 'off'
          ? state.subtitleTracks.find(item => item.id === activeId) : null;
        if (activeMeta && !activeMeta.burn_in_only) {
          const entry = trackStore[activeId];
          const usable = entry && (entry.kind !== 'jassub' || !jassubState.failed);
          const activeOp = trackLoading[activeId];
          const loading = !!(activeOp && session.current(activeOp) && !activeOp.finished);
          if ((!usable || force) && (!loading || force)) {
            if (force && entry && entry.loaded) {
              // Data plane is decoupled from <video>; only re-render/re-apply on transport fallback.
              applyActiveSubtitle();
              return;
            }
            if (isAssTrack(activeMeta)) addAssTrack(plan, activeMeta, 0);
            else addSubtitleTrack(plan, activeMeta, 0);
          }
        }
        applyActiveSubtitle();
        return;
      }

      clearSubtitleTracks();
      state.subtitleSignature = subtitleSignature(plan);
      // Every <track> downloads at once; dozens would starve the stream.
      const lazy = state.subtitleTracks.length > 6;
      state.subtitleTracks.forEach(track => {
        if (track.burn_in_only || (lazy && track.id !== state.activeSubtitle)) return;
        if (isAssTrack(track)) addAssTrack(plan, track, 0);
        else addSubtitleTrack(plan, track, 0);
      });

      applyActiveSubtitle();
    }

    function trackPref() {
      return (state.trackScope && readTrackPrefs()[state.trackScope]) || null;
    }

    function writeTrackPref(patch) {
      if (!state.trackScope) return;
      const all = readTrackPrefs();
      const keys = Object.keys(all);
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

    function appendSubtitleSources(menu) {
      const action = (role, label, detail) => {
        const item = window.LiteJelly.popupItem({ role: 'menuitem', label: label, detail: detail });
        item.dataset.role = role;
        menu.appendChild(item);
      };

      const divider = document.createElement('div');
      divider.className = 'popup-divider';
      menu.appendChild(divider);
      action('upload', 'Add a subtitle file\u2026', 'From this device');
      action('search', 'Search OpenSubtitles\u2026', 'Set up in Admin');
    }

    function renderSubtitleMenu() {
      const menu = el.subtitleMenu;
      menu.replaceChildren();
      updateSubtitleLabel();
      const headRow = document.createElement('div');
      headRow.className = 'popup-head-row';
      headRow.appendChild(window.LiteJelly.popupHeading('Subtitles'));
      if (state.subtitleTracks.length) {
        const count = document.createElement('span');
        count.className = 'popup-count';
        count.textContent = state.subtitleTracks.length +
          (state.subtitleTracks.length === 1 ? ' track' : ' tracks');
        headRow.appendChild(count);
      }
      menu.appendChild(headRow);

      const makeItem = (id, label, detail) => {
        const item = window.LiteJelly.popupItem({
          role: 'menuitemradio',
          checked: state.activeSubtitle === id,
          label: label,
          detail: detail
        });
        item.dataset.trackId = id;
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

      appendSubtitleSources(menu);
    }

    function syncSubtitleButton() {
      const count = state.subtitleTracks.length;
      el.btnSubtitles.classList.toggle('unavailable', count === 0);
      el.btnSubtitles.setAttribute('aria-label',
        count ? 'Subtitles, ' + count + ' available' : 'No subtitles available');
    }

    function matchPreviousSubtitle(tracks, prevTrack) {
      if (!prevTrack) return '';
      const usable = tracks.filter(track => !track.burn_in_only);
      if (!usable.length) return 'off';
      const prevLang = (prevTrack.language || '').toLowerCase();
      const prevLabel = (prevTrack.label || '').toLowerCase();
      if (prevLabel) {
        const exact = usable.find(track =>
          (track.label || '').toLowerCase() === prevLabel &&
          (!prevLang || (track.language || '').toLowerCase() === prevLang));
        if (exact) return exact.id;
      }
      if (prevLang && prevLang !== 'und') {
        const sameLang = usable.filter(track => (track.language || '').toLowerCase() === prevLang);
        const exactForced = sameLang.filter(track => !!track.forced === !!prevTrack.forced);
        const notForced = sameLang.filter(track => !track.forced);
        const choice = exactForced[0] || notForced[0] || sameLang[0];
        if (choice) return choice.id;
      }
      if (prevLabel) {
        const byLabel = usable.find(track => (track.label || '').toLowerCase() === prevLabel);
        if (byLabel) return byLabel.id;
      }
      return '';
    }

    function buildSubtitleMenu(plan, autoSelect) {
      const prevTracks = Array.isArray(state.subtitleTracks) ? state.subtitleTracks : [];
      const prevActiveId = state.activeSubtitle;
      const prevActive = prevActiveId && prevActiveId !== 'off'
        ? prevTracks.find(track => track.id === prevActiveId) : null;
      state.subtitleTracks = Array.isArray(plan.subtitles) ? plan.subtitles : [];
      if (state.subtitleSignature && state.subtitleSignature !== subtitleSignature(plan)) {
        clearSubtitleTracks();
      }

      if (autoSelect) {
        state.activeSubtitle = preferredSubtitle(state.subtitleTracks);
      } else if (prevActiveId && prevActiveId !== 'off' &&
                 !state.subtitleTracks.some(track => track.id === prevActiveId)) {
        state.activeSubtitle = matchPreviousSubtitle(state.subtitleTracks, prevActive) ||
          preferredSubtitle(state.subtitleTracks);
      }

      syncSubtitleButton();
      renderSubtitleMenu();
    }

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

    async function uploadSubtitle(name, buffer, plan) {
      if (!plan) return;
      const operation = session.next('subtitle-source');
      deps.showToast('Adding ' + name + '\u2026', 4000);
      let response;
      try {
        response = await deps.postJSON(API.subtitleUpload, {
          id: plan.id,
          name: name,
          data: base64Of(buffer)
        }, operation.signal);
      } catch (err) {
        if (!session.current(operation)) return;
        deps.showToast('Could not reach the server', 4000);
        return;
      }

      if (!session.current(operation)) return;
      if (response.status === 401 || response.status === 403) {
        deps.showToast('Sign in on the admin page to add subtitles', 5000);
        return;
      }
      let body = null;
      try { body = await response.json(); } catch (err) { /* reported below */ }
      if (!session.current(operation)) return;
      if (!response.ok || !body || !body.ok) {
        deps.showToast((body && body.error) || 'Could not add that subtitle', 5000);
        return;
      }

      adoptSubtitleTracks(plan, body.subtitles, body.track);
      deps.showToast('Subtitle added', 2500);
    }

    function pickSubtitleFile() {
      if (!el.subtitleFile || !state.playback) return;
      deps.closeSubtitleMenu();
      el.subtitleFile.value = '';
      el.subtitleFile._generation = session.generation;
      el.subtitleFile.click();
    }

    function onSubtitleFileChosen() {
      const file = el.subtitleFile.files && el.subtitleFile.files[0];
      if (!file) return;
      const generation = el.subtitleFile._generation == null
        ? session.generation : el.subtitleFile._generation;
      const plan = state.playback;
      if (file.size > MAX_SUBTITLE_UPLOAD) {
        deps.showToast('Subtitle files are limited to 2 MB', 4000);
        return;
      }
      const reader = new FileReader();
      reader.onerror = () => deps.showToast('Could not read that file', 4000);
      reader.onload = () => {
        if (session.active && generation === session.generation) {
          uploadSubtitle(file.name, reader.result, plan);
        }
      };
      reader.readAsArrayBuffer(file);
    }

    let searchReturnFocus = null;

    function searchPanelOpen() {
      return !!el.searchPanel && !el.searchPanel.classList.contains('hidden');
    }

    function closeSubtitleSearch(restoreFocus) {
      const wasOpen = searchPanelOpen();
      session.cancel('subtitle-search');
      session.cancel('subtitle-source');
      el.searchPanel.classList.add('hidden');
      const target = (searchReturnFocus && document.contains(searchReturnFocus) &&
        searchReturnFocus.offsetParent !== null)
        ? searchReturnFocus
        : el.btnSubtitles;
      searchReturnFocus = null;
      if (wasOpen && restoreFocus && target && target.offsetParent !== null) {
        target.focus();
      }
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

    function formatFps(fps) {
      const n = Number(fps);
      if (!isFinite(n) || n <= 0) return '';
      return String(Math.round(n * 1000) / 1000);
    }

    function buildSearchResults(plan, results, videoFps) {
      const fragment = document.createDocumentFragment();
      const vFps = Number(videoFps) || 0;
      results.forEach(result => {
        const row = document.createElement('button');
        row.type = 'button';
        row.className = 'search-result';
        row.dataset.fileId = String(result.file_id);
        row.dataset.language = result.language || '';

        const nameRow = document.createElement('span');
        nameRow.className = 'search-result-name';
        nameRow.textContent = result.release || 'Untitled release';
        if (result.hash_match) {
          const badge = document.createElement('span');
          badge.className = 'search-result-badge';
          badge.textContent = 'Exact match';
          nameRow.appendChild(badge);
        }
        row.appendChild(nameRow);

        const rFps = Number(result.fps) || 0;
        const fpsMismatch = vFps > 0 && rFps > 0 && Math.abs(rFps - vFps) > 0.2;
        const notes = [];
        if (rFps > 0) notes.push(formatFps(rFps) + ' fps');
        if (result.downloads) notes.push(formatCount(result.downloads) + ' downloads');
        if (result.from_trusted) notes.push('trusted uploader');
        if (result.hearing_impaired) notes.push('SDH');
        const hint = document.createElement('span');
        hint.className = 'search-result-hint';
        hint.textContent = notes.join(' \u00b7 ');
        if (fpsMismatch) {
          const warn = document.createElement('span');
          warn.className = 'search-result-warn';
          warn.textContent = 'FPS mismatch (video ' + formatFps(vFps) + ')';
          hint.appendChild(warn);
        }
        row.appendChild(hint);
        fragment.appendChild(row);
      });
      return fragment;
    }

    async function runSubtitleSearch() {
      const plan = state.playback;
      if (!plan) return;
      const operation = session.next('subtitle-search');
      state.searchLanguage = el.searchLanguage.value || DEFAULT_SUBTITLE_LANGUAGE;
      el.searchResults.replaceChildren();
      el.searchStatus.textContent = 'Searching\u2026';

      const url = API.subtitleSearch + '?id=' + encodeURIComponent(plan.id) +
        '&language=' + encodeURIComponent(state.searchLanguage) +
        '&q=' + encodeURIComponent(el.searchQuery.value || '');
      let body;
      try {
        const response = await fetch(url, {
          credentials: 'same-origin',
          headers: { Accept: 'application/json' },
          signal: operation.signal
        });
        if (!session.current(operation)) return;
        if (response.status === 401) {
          el.searchStatus.textContent = 'Sign in to search OpenSubtitles.';
          return;
        }
        if (response.status === 403) {
          el.searchStatus.textContent = 'OpenSubtitles downloads are disabled for your account.';
          return;
        }
        body = await response.json();
      } catch (err) {
        if (!session.current(operation)) return;
        el.searchStatus.textContent = 'Could not reach the server.';
        return;
      }
      if (!session.current(operation)) return;
      if (!body || !body.ok) {
        el.searchStatus.textContent = (body && body.error) || 'Search failed.';
        return;
      }
      const results = body.results || [];
      if (!results.length) {
        el.searchStatus.textContent = 'Nothing found for that title and language.';
        return;
      }
      const videoFps = Number(body.video_fps) || 0;
      const exactCount = results.filter(r => r && r.hash_match).length;
      const statusParts = [results.length + ' found'];
      if (exactCount > 0) statusParts.push(exactCount + ' exact match' + (exactCount === 1 ? '' : 'es'));
      if (videoFps > 0) statusParts.push('video ' + formatFps(videoFps) + ' fps');
      el.searchStatus.textContent = statusParts.join(' \u00b7 ');
      el.searchResults.replaceChildren(buildSearchResults(plan, results, videoFps));
    }

    function openSubtitleSearch() {
      if (!state.playback) return;
      const active = document.activeElement;
      searchReturnFocus = (active && active !== document.body &&
        (!el.subtitleMenu || !el.subtitleMenu.contains(active)))
        ? active : el.btnSubtitles;
      deps.closeSubtitleMenu();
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

    async function fetchSubtitle(fileId, language) {
      const plan = state.playback;
      if (!plan) return;
      const operation = session.next('subtitle-source');
      el.searchStatus.textContent = 'Downloading\u2026';
      let response;
      try {
        response = await deps.postJSON(API.subtitleFetch, {
          id: plan.id, file_id: Number(fileId), language: language
        }, operation.signal);
      } catch (err) {
        if (!session.current(operation)) return;
        el.searchStatus.textContent = 'Could not reach the server.';
        return;
      }
      let body = null;
      try { body = await response.json(); } catch (err) { /* reported below */ }
      if (!session.current(operation)) return;
      if (!response.ok || !body || !body.ok) {
        el.searchStatus.textContent = (body && body.error) || 'Could not download it.';
        return;
      }
      adoptSubtitleTracks(plan, body.subtitles, body.track);
      closeSubtitleSearch(false);
      deps.showToast('Subtitle added', 2500);
    }

    async function selectSubtitle(trackId, silent) {
      const plan = state.playback;
      if (!plan) return;

      const track = state.subtitleTracks.find(item => item.id === trackId);

      if ((track && track.burn_in_only) || state.burnSubtitle) {
        state.burnSubtitle = track && track.burn_in_only ? trackId : '';
        state.activeSubtitle = trackId;
        deps.showToast('Updating subtitle rendering...', 3000);
        deps.closeSubtitleMenu();
        try {
          const next = await deps.restartStream({ sub: state.burnSubtitle });
          if (!next) return;
          renderSubtitleMenu();
        } catch (err) {
          deps.showToast('Could not enable that track: ' + err.message, 4000);
        }
        return;
      }

      state.activeSubtitle = trackId;
      if (!silent) {
        writeTrackPref({ subtitle: trackId === 'off' ? 'off' : ((track && track.language) || 'on') });
      }
      attachSubtitleTracks();
      renderSubtitleMenu();
      deps.closeSubtitleMenu();
      if (!silent) {
        deps.showToast(trackId === 'off' ? 'Subtitles off'
          : 'Subtitles: ' + (track ? track.label : ''), 1800);
      }
    }

    function resetSubtitlePref() {
      forgetTrackPref();
      deps.showToast('Using the file\u2019s own tracks', 2000);
      selectSubtitle(preferredSubtitle(state.subtitleTracks), true);
    }

    function formatSubCodec(meta) {
      if (!meta) return '';
      const raw = String(meta.codec || meta.format || '').trim().toLowerCase();
      const map = {
        ass: 'ASS',
        ssa: 'SSA',
        srt: 'SRT',
        subrip: 'SRT',
        vtt: 'WebVTT',
        webvtt: 'WebVTT',
        mov_text: 'MovText',
        pgs: 'PGS',
        hdmv_pgs_subtitle: 'PGS',
        dvd_subtitle: 'VobSub',
        vobsub: 'VobSub',
        dvb_subtitle: 'DVB',
        subviewer: 'SubViewer',
        microdvd: 'MicroDVD',
        text: 'Text'
      };
      if (map[raw]) return map[raw];
      if (meta.is_ass) return 'ASS';
      return raw ? raw.toUpperCase() : 'Text';
    }

    function rendererLabel(entry, meta) {
      if (meta && meta.burn_in_only) return 'burn-in';
      if (!entry) return '';
      if (entry.kind === 'jassub') return 'JASSUB';
      if (entry.kind === 'ass-json') return 'ASS-DOM';
      if (entry.kind === 'vtt') return 'VTT-DOM';
      return entry.kind || '';
    }

    function getDiagnostics(nowSec) {
      const activeId = state.activeSubtitle;
      const meta = activeId && activeId !== 'off'
        ? state.subtitleTracks.find(item => item.id === activeId) : null;
      const entry = activeId && activeId !== 'off' ? trackStore[activeId] : null;
      const op = activeId ? trackLoading[activeId] : null;
      const loading = !!(op && session.current(op) && !op.finished);
      const subClock = Math.max(0, (nowSec || 0) - (state.subtitleOffset || 0) / 1000);
      let cueCount = null;
      let currentCue = null;
      let nextCueStart = null;
      if (entry && entry.kind === 'jassub') {
        cueCount = typeof entry.dialogueCount === 'number' ? entry.dialogueCount : null;
      } else if (entry && Array.isArray(entry.cues)) {
        cueCount = entry.cues.length;
        for (let i = 0; i < entry.cues.length; i++) {
          const c = entry.cues[i];
          if (c.start <= subClock && c.end > subClock) {
            if (!currentCue) currentCue = { start: c.start, end: c.end };
          } else if (c.start > subClock && (nextCueStart === null || c.start < nextCueStart)) {
            nextCueStart = c.start;
          }
        }
      }
      return {
        label: meta ? meta.label : (activeId === 'off' ? 'Off' : 'On'),
        kind: entry ? entry.kind : '',
        sourceCodec: formatSubCodec(meta),
        sourceKind: meta ? (meta.kind === 'external' ? 'external' : 'embedded') : '',
        renderer: rendererLabel(entry, meta),
        loaded: !!entry,
        loading: loading,
        error: activeId ? (trackErrors[activeId] || '') : '',
        cueCount: cueCount,
        clockSec: subClock,
        currentCue: currentCue,
        nextCueStart: nextCueStart
      };
    }

    return {
      clearTracks: clearSubtitleTracks,
      startTicker: startSubtitleTicker,
      stopTicker: stopSubtitleTicker,
      placeLayer: placeSubtitleLayer,
      attachTracks: attachSubtitleTracks,
      renderFrame: renderSubtitleFrame,
      realign: realign,
      paintCues: paintCues,
      getDiagnostics: getDiagnostics,
      trackPref: trackPref,
      writeTrackPref: writeTrackPref,
      forgetTrackPref: forgetTrackPref,
      appendPrefNote: appendPrefNote,
      buildMenu: buildSubtitleMenu,
      renderMenu: renderSubtitleMenu,
      pickFile: pickSubtitleFile,
      onFileChosen: onSubtitleFileChosen,
      openSearch: openSubtitleSearch,
      searchPanelOpen: searchPanelOpen,
      closeSearch: closeSubtitleSearch,
      runSearch: runSubtitleSearch,
      fetch: fetchSubtitle,
      select: selectSubtitle,
      resetPref: resetSubtitlePref
    };
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.createSubtitles = createSubtitles;
  window.LiteJelly.trimLabel = trimLabel;
})();
