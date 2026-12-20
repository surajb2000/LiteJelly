/* On-demand Home rails for a viewer's extension library and in-progress episodes. */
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

    function buildSection(label, cards, withMore) {
      const section = document.createElement('section');
      section.className = 'rail-section ' + SECTION_CLASS;
      const head = document.createElement('div');
      head.className = 'rail-head';
      const heading = document.createElement('h2');
      heading.className = 'rail-title';
      heading.textContent = label;
      head.appendChild(heading);
      if (withMore) {
        const more = document.createElement('button');
        more.type = 'button';
        more.className = 'rail-more';
        more.textContent = 'Browse sources';
        more.addEventListener('click', event => {
          event.stopPropagation();
          window.location.href = '/extensions';
        });
        head.appendChild(more);
      }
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
        const left = entry.duration > 0 ? Math.max(0, entry.duration - entry.position) : 0;
        const card = buildCard({
          title: entry.series_title || entry.title || 'Episode',
          subtitle: entry.series_title ? entry.title : '',
          meta: left ? deps.formatTime(left) + ' left' : 'Resume',
          label: 'Resume ' + (entry.series_title ? entry.series_title + ' \u00b7 ' : '') + (entry.title || ''),
          poster: entry.poster_url,
          progress: entry.duration > 0 ? entry.position / entry.duration : 0
        });
        // The library click handler plays any card carrying a video id.
        card.dataset.id = entry.video_id;
        return card;
      });
    }

    function libraryCards() {
      return (data.items || []).map(item => {
        const card = buildCard({
          title: item.title || item.item_id,
          subtitle: item.ext_name || '',
          meta: item.media_type === 'movie' ? 'Film' : (item.media_type === 'anime' ? 'Anime' : 'Series'),
          label: 'Open ' + (item.title || item.item_id),
          poster: item.poster_url,
          progress: 0
        });
        card.addEventListener('click', event => {
          event.stopPropagation();
          window.location.href = '/extensions?ext=' + encodeURIComponent(item.ext_id) +
            '&item=' + encodeURIComponent(item.item_id);
        });
        return card;
      });
    }

    function paint(rails) {
      Array.prototype.slice.call(rails.querySelectorAll('.' + SECTION_CLASS))
        .forEach(node => node.parentNode.removeChild(node));
      if (!data) return;
      const fragment = document.createDocumentFragment();
      const resume = resumeCards();
      if (resume.length) fragment.appendChild(buildSection('Continue watching \u00b7 Online', resume, false));
      const library = libraryCards();
      if (library.length) fragment.appendChild(buildSection('My Library', library, true));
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
      }
      paint(rails);
      if (!data || Date.now() - fetchedAt > REFRESH_MS) refresh(url);
    }

    return { render: render };
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.createExtHome = createExtHome;
})();
