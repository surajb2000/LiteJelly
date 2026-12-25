/* Lazily fetches a viewer's extension library for the Anime/Shows/Films rails and
 * pages (via setExternal), and paints the online Continue watching rail on Home.
 */
(function () {
  'use strict';

  const REFRESH_MS = 15000;
  const SECTION_CLASS = 'ext-home-section';

  function createExtHome(deps) {
    let data = null;
    let dataUrl = '';
    let fetchedAt = 0;
    let inflight = false;
    let lastRails = null;

    function setText(node, value) {
      if (node) node.textContent = value == null ? '' : String(value);
    }

    function buildCard(opts) {
      const card = deps.cardTemplate.content.firstElementChild.cloneNode(true);
      card.classList.add('rail-card', 'shape-poster');
      card.setAttribute('aria-label', opts.label);
      card.title = opts.title;
      setText(card.querySelector('.card-title'), opts.title);
      const letter = card.querySelector('.card-letter');
      setText(letter, (opts.title || '?').charAt(0).toUpperCase());

      const sub = card.querySelector('.card-subtitle');
      if (opts.subtitle) {
        setText(sub, opts.subtitle);
        sub.classList.remove('hidden');
      }
      const meta = card.querySelector('.card-meta');
      const metaText = document.createElement('span');
      metaText.textContent = opts.meta || '';
      meta.replaceChildren(metaText);

      if (opts.progress > 0.01) {
        const wrap = card.querySelector('.card-progress');
        wrap.classList.remove('hidden');
        wrap.querySelector('.card-progress-fill').style.width = (Math.min(1, opts.progress) * 100).toFixed(1) + '%';
      }

      const img = card.querySelector('.thumb-img');
      if (opts.poster) {
        // Not loading="lazy": inside the padding-ratio thumb box it can never fire.
        img.alt = '';
        img.addEventListener('load', () => {
          img.classList.add('loaded');
          if (letter) letter.classList.add('hidden');
        }, { once: true });
        img.addEventListener('error', () => img.removeAttribute('src'), { once: true });
        img.src = opts.poster;
      }
      return card;
    }

    function buildSection(label, cards) {
      const section = document.createElement('section');
      section.className = 'rail-section ' + SECTION_CLASS;
      const head = document.createElement('div');
      head.className = 'rail-head';
      const heading = document.createElement('h2');
      heading.className = 'rail-title';
      heading.textContent = label;
      head.appendChild(heading);
      section.appendChild(head);
      const row = document.createElement('div');
      row.className = 'rail';
      row.setAttribute('role', 'list');
      cards.forEach(card => row.appendChild(card));
      section.appendChild(row);
      return section;
    }

    function resumeCards() {
      return (data.recent || []).map(entry => {
        const started = entry.position > 0;
        const left = started && entry.duration > 0 ? Math.max(0, entry.duration - entry.position) : 0;
        const watched = Number(entry.watched_count || 0);
        const total = Number(entry.total_episodes || 0);
        let meta = 'Resume';
        let progress = 0;
        if (entry.is_next_up && !started) {
          meta = total > 0 ? 'Up next \u00b7 ' + watched + '/' + total : 'Up next';
          progress = total > 0 && watched > 0 ? watched / total : 0;
        } else {
          meta = left ? deps.formatTime(left) + ' left' : 'Resume';
          progress = entry.duration > 0 ? entry.position / entry.duration : 0;
        }
        const epTitle = entry.episode
          ? 'Ep ' + entry.episode + (entry.title ? ' \u00b7 ' + entry.title : '')
          : (entry.title || '');
        const card = buildCard({
          title: entry.series_title || entry.title || 'Episode',
          subtitle: entry.series_title ? epTitle : '',
          meta: meta,
          label: (entry.is_next_up && !started ? 'Play next ' : 'Resume ') +
            (entry.series_title ? entry.series_title + ' \u00b7 ' : '') + (entry.title || ''),
          poster: entry.poster_url,
          progress: progress
        });
        card.dataset.id = entry.video_id;
        if (entry.ext_id && entry.item_id) {
          card.dataset.extSeriesHref = '/extensions?ext=' + encodeURIComponent(entry.ext_id) +
            '&item=' + encodeURIComponent(entry.item_id);
          const titleEl = card.querySelector('.card-title');
          if (titleEl) {
            titleEl.classList.add('continue-series-link');
            titleEl.title = 'Open series';
          }
        }
        return card;
      });
    }

    function paint(rails) {
      Array.prototype.slice.call(rails.querySelectorAll('.' + SECTION_CLASS))
        .forEach(node => node.parentNode.removeChild(node));
      if (!data) return;
      const fragment = document.createDocumentFragment();
      const resume = resumeCards();
      if (resume.length) fragment.appendChild(buildSection('Continue watching \u00b7 Online', resume));
      rails.insertBefore(fragment, rails.firstChild);
    }

    function refresh(url) {
      if (inflight) return;
      inflight = true;
      deps.getJSON(url).then(result => {
        if (url === dataUrl) data = result || { items: [], recent: [] };
      }).catch(() => {
        if (url === dataUrl) data = data || { items: [], recent: [] };
      }).then(() => {
        inflight = false;
        fetchedAt = Date.now();
        if (deps.setExternal && data) deps.setExternal(data.items || []);
        if (lastRails && document.body.contains(lastRails) && !lastRails.classList.contains('hidden')) {
          paint(lastRails);
        }
      });
    }

    function render(rails) {
      lastRails = rails;
      // Cached per viewer, so switching profile never shows someone else's shelf.
      const url = deps.withViewer('/api/extensions/library');
      if (url !== dataUrl) {
        dataUrl = url;
        data = null;
        fetchedAt = 0;
        // Another viewer's shelf must not linger while this one loads.
        if (deps.setExternal) deps.setExternal([]);
      }
      paint(rails);
      if (!data || Date.now() - fetchedAt > REFRESH_MS) refresh(url);
    }

    return { render: render };
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.createExtHome = createExtHome;
})();
