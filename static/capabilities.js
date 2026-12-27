/* Lazy-loaded device media capability probe (F1/AV1: HEVC, 10-bit H.264, HDR, AC-3/EAC-3, 5.1). */
(function () {
  'use strict';

  var CACHE_KEY = 'litejelly_caps_v2';
  var NONE_SENTINEL = 'none';
  var cachedRaw = null;
  var inflight = null;

  function save(val) {
    var stored = val || NONE_SENTINEL;
    cachedRaw = stored;
    try { sessionStorage.setItem(CACHE_KEY, stored); } catch (e) {}
    return stored === NONE_SENTINEL ? '' : stored;
  }

  function loadRaw() {
    if (cachedRaw !== null) { return cachedRaw; }
    try {
      var stored = sessionStorage.getItem(CACHE_KEY);
      if (stored !== null) { cachedRaw = stored; return stored; }
    } catch (e) {}
    return null;
  }

  function loadParam() {
    var raw = loadRaw();
    return (!raw || raw === NONE_SENTINEL) ? '' : raw;
  }

  function canVideo(video, mime) {
    try {
      if (window.MediaSource && typeof MediaSource.isTypeSupported === 'function' && MediaSource.isTypeSupported(mime)) {
        return true;
      }
    } catch (e) {}
    try {
      return video.canPlayType(mime) === 'probably';
    } catch (e) {
      return false;
    }
  }

  function probeAudio(mc, video, contentType, channels) {
    if (mc && typeof mc.decodingInfo === 'function') {
      return mc.decodingInfo({
        type: 'media-source',
        audio: { contentType: contentType, channels: String(channels || 2), bitrate: 384000, samplerate: 48000 }
      }).then(function (info) {
        return !!(info && info.supported);
      }).catch(function () { return false; });
    }
    try { return Promise.resolve(video.canPlayType(contentType) === 'probably'); }
    catch (e) { return Promise.resolve(false); }
  }

  function probeAll() {
    if (inflight) { return inflight; }
    var video = document.createElement('video');
    var caps = [];
    if (canVideo(video, 'video/mp4; codecs="hvc1.1.6.L120.B0"')) { caps.push('hevc'); }
    // Probe 10-bit HEVC Main 10 separately (including muxed AAC when MediaSource is present),
    // because many browsers advertise 8-bit Main while rejecting Main 10 chunks in MSE/HLS.
    var hevc10Mime = 'video/mp4; codecs="hvc1.2.4.L120.B0"';
    var hevc10Muxed = 'video/mp4; codecs="hvc1.2.4.L120.B0, mp4a.40.2"';
    var hevc10Ok = canVideo(video, hevc10Mime);
    if (hevc10Ok && window.MediaSource && typeof MediaSource.isTypeSupported === 'function') {
      try { hevc10Ok = MediaSource.isTypeSupported(hevc10Muxed); } catch (e) { hevc10Ok = false; }
    }
    if (hevc10Ok) { caps.push('hevc10'); }
    if (canVideo(video, 'video/mp4; codecs="avc1.6e0028"')) { caps.push('h10'); }
    try {
      if (window.matchMedia && window.matchMedia('(dynamic-range: high)').matches) {
        caps.push('hdr');
      }
    } catch (e) {}

    var mc = navigator.mediaCapabilities;
    inflight = Promise.all([
      probeAudio(mc, video, 'audio/mp4; codecs="ac-3"', 6),
      probeAudio(mc, video, 'audio/mp4; codecs="ec-3"', 6),
      probeAudio(mc, video, 'audio/mp4; codecs="mp4a.40.2"', 6)
    ]).then(function (res) {
      if (res[0]) { caps.push('ac3'); }
      if (res[1]) { caps.push('eac3'); }
      if (res[2]) { caps.push('s51'); }
      return save(caps.join(','));
    }).catch(function () {
      return save(caps.join(','));
    });
    return inflight;
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.getCapsParam = loadParam;
  window.LiteJelly.probeCapabilities = probeAll;
  window.LiteJelly.capsReady = loadRaw() !== null ? Promise.resolve(loadParam()) : probeAll();
})();
