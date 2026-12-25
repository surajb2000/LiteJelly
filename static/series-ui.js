/* Shared series detail UI primitives (watch-state SVG button, tooltips,
 * series completion bar, and episode completion bar) used by BOTH local
 * series pages (index.html / library-view.js) and external series pages
 * (extensions.html / extensions.js) so one change updates both.
 */
(function () {
  'use strict';

  function episodeWatchState(row) {
    if (row && typeof row === 'object') {
      if (row.finished) { return 'watched'; }
      if (row.duration > 0 && row.position > 0) { return 'in-progress'; }
      return 'not-started';
    }
    return row ? 'watched' : 'not-started';
  }

  function watchStateSvg(stateName) {
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('aria-hidden', 'true');
    if (stateName === 'watched') {
      var bg = document.createElementNS(ns, 'circle');
      bg.setAttribute('cx', '12');
      bg.setAttribute('cy', '12');
      bg.setAttribute('r', '9');
      bg.setAttribute('fill', 'currentColor');
      bg.setAttribute('opacity', '0.18');
      var ring = document.createElementNS(ns, 'circle');
      ring.setAttribute('cx', '12');
      ring.setAttribute('cy', '12');
      ring.setAttribute('r', '9');
      ring.setAttribute('stroke', 'currentColor');
      ring.setAttribute('stroke-width', '2');
      var poly = document.createElementNS(ns, 'polyline');
      poly.setAttribute('points', '8.5 12.5 10.8 14.8 15.8 9.6');
      poly.setAttribute('stroke', 'currentColor');
      poly.setAttribute('stroke-width', '2.2');
      poly.setAttribute('stroke-linecap', 'round');
      poly.setAttribute('stroke-linejoin', 'round');
      svg.appendChild(bg);
      svg.appendChild(ring);
      svg.appendChild(poly);
    } else if (stateName === 'in-progress') {
      var pRing = document.createElementNS(ns, 'circle');
      pRing.setAttribute('cx', '12');
      pRing.setAttribute('cy', '12');
      pRing.setAttribute('r', '9');
      pRing.setAttribute('stroke', 'currentColor');
      pRing.setAttribute('stroke-width', '2');
      var arc = document.createElementNS(ns, 'path');
      arc.setAttribute('d', 'M12 7a5 5 0 0 1 5 5h-5V7z');
      arc.setAttribute('fill', 'currentColor');
      svg.appendChild(pRing);
      svg.appendChild(arc);
    } else {
      var eRing = document.createElementNS(ns, 'circle');
      eRing.setAttribute('cx', '12');
      eRing.setAttribute('cy', '12');
      eRing.setAttribute('r', '8.5');
      eRing.setAttribute('stroke', 'currentColor');
      eRing.setAttribute('stroke-width', '2');
      svg.appendChild(eRing);
    }
    return svg;
  }

  function paintWatchedButton(button, row, itemTitle) {
    var status = episodeWatchState(row);
    button.classList.add('episode-watch');
    button.classList.toggle('is-watched', status === 'watched');
    button.classList.toggle('is-in-progress', status === 'in-progress');
    button.classList.toggle('is-not-started', status === 'not-started');
    button.dataset.watchState = status;

    var label = status === 'watched' ? 'Watched'
      : (status === 'in-progress' ? 'In progress' : 'Not started');
    var suffix = itemTitle ? (': ' + itemTitle) : '';
    var actionLabel = status === 'watched'
      ? ('Watched \u2014 mark as unwatched' + suffix)
      : (label + ' \u2014 mark as watched' + suffix);

    var tooltip = document.createElement('span');
    tooltip.className = 'watch-tooltip';
    tooltip.setAttribute('aria-hidden', 'true');
    tooltip.textContent = label;

    button.replaceChildren(watchStateSvg(status), tooltip);
    button.setAttribute('aria-label', actionLabel);
    button.setAttribute('aria-pressed', status === 'watched' ? 'true' : 'false');
    button.title = status === 'watched' ? 'Mark as unwatched' : 'Mark as watched';
  }

  function createSeriesProgressWrap(id) {
    var wrap = document.createElement('span');
    if (id) { wrap.id = id; }
    wrap.className = 'series-progress-wrap';
    var text = document.createElement('span');
    text.className = 'series-progress-text';
    var track = document.createElement('span');
    track.className = 'series-progress';
    track.setAttribute('aria-hidden', 'true');
    var fill = document.createElement('span');
    fill.className = 'series-progress-fill';
    track.appendChild(fill);
    wrap.appendChild(text);
    wrap.appendChild(track);
    return wrap;
  }

  function updateSeriesProgressWrap(wrap, watched, total) {
    if (!wrap) { return; }
    var t = Number(total || 0);
    var w = Math.max(0, Math.min(t, Number(watched || 0)));
    if (t > 0) {
      wrap.hidden = false;
      wrap.classList.remove('hidden');
      var txt = wrap.querySelector('.series-progress-text');
      var fill = wrap.querySelector('.series-progress-fill');
      if (txt) { txt.textContent = w + ' / ' + t + ' watched'; }
      if (fill) { fill.style.width = ((w / t) * 100).toFixed(1) + '%'; }
    } else {
      wrap.hidden = true;
      wrap.classList.add('hidden');
    }
  }

  function createEpisodeProgressBar(fraction, extraClass) {
    var pct = Math.max(0, Math.min(1, Number(fraction || 0)));
    var bar = document.createElement('span');
    bar.className = 'episode-progress' + (extraClass ? (' ' + extraClass) : '');
    var fill = document.createElement('span');
    fill.style.width = (pct * 100).toFixed(1) + '%';
    bar.appendChild(fill);
    return bar;
  }

  var EPISODE_PAGE_SIZE = 50;

  function formatRangeLabel(slice, startIdx, endIdx, getNum) {
    if (typeof getNum === 'function' && slice.length) {
      var first = getNum(slice[0]);
      var last = getNum(slice[slice.length - 1]);
      var fValid = first != null && first !== '' && isFinite(Number(first)) && Number(first) > 0;
      var lValid = last != null && last !== '' && isFinite(Number(last)) && Number(last) > 0;
      if (fValid && lValid) {
        var a = Number(first);
        var b = Number(last);
        var fStr = Number.isInteger(a) ? String(a) : String(first);
        var lStr = Number.isInteger(b) ? String(b) : String(last);
        return a === b ? fStr : (fStr + '\u2013' + lStr);
      }
    }
    return (startIdx + 1) + '\u2013' + endIdx;
  }

  function createEpisodeRangeBar(itemsOrTotal, activePage, onSelect, getNum) {
    var isArray = Array.isArray(itemsOrTotal);
    var count = isArray ? itemsOrTotal.length : Number(itemsOrTotal || 0);
    if (count <= EPISODE_PAGE_SIZE) { return null; }
    var pages = Math.ceil(count / EPISODE_PAGE_SIZE);
    var cur = Math.max(0, Math.min(pages - 1, Number(activePage || 0)));
    var bar = document.createElement('div');
    bar.className = 'episode-range-bar';
    bar.setAttribute('role', 'tablist');
    bar.setAttribute('aria-label', 'Episode ranges');
    for (var p = 0; p < pages; p++) {
      (function (pageIdx) {
        var start = pageIdx * EPISODE_PAGE_SIZE;
        var end = Math.min(count, start + EPISODE_PAGE_SIZE);
        var label = isArray
          ? formatRangeLabel(itemsOrTotal.slice(start, end), start, end, getNum)
          : ((start + 1) + '\u2013' + end);
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.role = 'tab';
        btn.className = 'episode-range-pill' + (pageIdx === cur ? ' is-active' : '');
        btn.setAttribute('aria-selected', pageIdx === cur ? 'true' : 'false');
        btn.textContent = label;
        btn.addEventListener('click', function () {
          if (typeof onSelect === 'function') { onSelect(pageIdx); }
        });
        bar.appendChild(btn);
      })(p);
    }
    return bar;
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.seriesUi = {
    EPISODE_PAGE_SIZE: EPISODE_PAGE_SIZE,
    episodeWatchState: episodeWatchState,
    watchStateSvg: watchStateSvg,
    paintWatchedButton: paintWatchedButton,
    createSeriesProgressWrap: createSeriesProgressWrap,
    updateSeriesProgressWrap: updateSeriesProgressWrap,
    createEpisodeProgressBar: createEpisodeProgressBar,
    createEpisodeRangeBar: createEpisodeRangeBar
  };
})();
