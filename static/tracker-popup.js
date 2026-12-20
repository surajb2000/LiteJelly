/* Completes the OAuth popup flow under strict CSP (no inline scripts). */
(function () {
  'use strict';
  var box = document.getElementById('tracker-auth-result');
  if (!box) { return; }
  var raw = box.getAttribute('data-payload') || '';
  try {
    var payload = JSON.parse(raw);
    if (window.opener) {
      window.opener.postMessage(payload, window.location.origin);
    }
    setTimeout(function () { window.close(); }, 1200);
  } catch (err) {
    /* ignore */
  }
})();
