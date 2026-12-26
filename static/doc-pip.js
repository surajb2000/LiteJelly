/* Lazy-loaded Document Picture-in-Picture helper (loaded when the video player opens).
 * Moves #video-player, #subtitle-layer, and #subtitle-stage into a floating always-on-top
 * window so SRT/VTT and ASS/JASSUB subtitles render inside PiP while the main tab stays browsable.
 */
(function () {
  'use strict';

  var pipWin = null;
  var savedNodes = null;
  var onStateChange = null;

  function isOpen() {
    return !!(pipWin && !pipWin.closed);
  }

  function restore(playerEl) {
    var win = pipWin;
    var nodes = savedNodes;
    pipWin = null;
    savedNodes = null;
    if (nodes && playerEl) {
      var anchor = playerEl.firstChild;
      nodes.forEach(function (n) {
        if (n) { playerEl.insertBefore(n, anchor); }
      });
      window.dispatchEvent(new Event('resize'));
    }
    if (win && !win.closed) {
      try { win.close(); } catch (_) {}
    }
    if (onStateChange) { onStateChange(); }
  }

  function open(opts) {
    var v = opts.video;
    var playerEl = opts.player;
    onStateChange = opts.onChange || null;
    if (!window.documentPictureInPicture || typeof window.documentPictureInPicture.requestWindow !== 'function') {
      return Promise.reject(new Error('unsupported'));
    }
    var w = 560;
    var h = (v && v.videoWidth && v.videoHeight)
      ? Math.max(220, Math.min(480, Math.round(w * v.videoHeight / v.videoWidth)))
      : 315;
    return window.documentPictureInPicture.requestWindow({ width: w, height: h }).then(function (win) {
      pipWin = win;
      var d = win.document;
      ['tokens.css', 'style.css'].forEach(function (file) {
        var lk = d.createElement('link');
        lk.rel = 'stylesheet';
        lk.href = '/static/' + file;
        d.head.appendChild(lk);
      });
      var st = d.createElement('style');
      st.textContent =
        'html,body{margin:0;width:100%;height:100%;background:#000;overflow:hidden}' +
        '.pip-host{position:relative;width:100%;height:100%;background:#000;cursor:pointer}' +
        '#video-player{width:100%;height:100%;object-fit:contain;display:block}' +
        '.pip-bar{position:absolute;top:10px;right:10px;display:flex;gap:6px;opacity:0;transition:opacity .15s;z-index:25}' +
        '.pip-host:hover .pip-bar,.pip-bar:focus-within{opacity:1}' +
        '.pip-btn{background:rgba(15,20,24,.82);color:#fff;border:1px solid rgba(255,255,255,.24);border-radius:999px;padding:6px 12px;font:600 12px/1 var(--font-stack,sans-serif);cursor:pointer}';
      d.head.appendChild(st);

      var host = d.createElement('div');
      host.className = 'pip-host';
      savedNodes = [v, opts.subtitleLayer, opts.subtitleStage];
      savedNodes.forEach(function (n) {
        if (n) { host.appendChild(n); }
      });

      var bar = d.createElement('div');
      bar.className = 'pip-bar';
      var back = d.createElement('button');
      back.type = 'button';
      back.className = 'pip-btn';
      back.textContent = 'Return to player';
      back.addEventListener('click', function (e) {
        e.stopPropagation();
        restore(playerEl);
      });
      bar.appendChild(back);
      host.appendChild(bar);
      host.addEventListener('click', function () {
        if (opts.onTogglePlay) { opts.onTogglePlay(); }
      });
      d.body.appendChild(host);

      win.addEventListener('pagehide', function () {
        if (pipWin === win) { restore(playerEl); }
      });
      window.dispatchEvent(new Event('resize'));
      if (onStateChange) { onStateChange(); }
      return win;
    });
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.docPip = { open: open, close: restore, isOpen: isOpen };
})();
