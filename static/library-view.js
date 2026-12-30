/* Library browsing, grouping, search indexing, home hero/rails,
 * series detail rendering, card templates, and lazy thumbnail loading.
 */
(function () {
 'use strict';

 const COMBINING_MARKS = /[\u0300-\u036f]/g;
 // Only punctuation is replaced: a class of "not a-z0-9" would erase
 // Japanese and Cyrillic titles entirely.
 const PUNCTUATION = /[\s\-_.,:;!?()[\]{}'"’‘“”/\\|~`@#$%^&*+=<>]+/g;
 const EPISODE_TOKEN = /^s?(\d{1,3})[xe](\d{1,3})$/;

 const RAILS = [
  { category: 'shows', label: 'Shows' },
  { category: 'anime', label: 'Anime' },
  { category: 'movies', label: 'Films' },
  { category: 'unrecognized', label: 'Unrecognized' }
 ];
 const RAIL_LIMIT = 20;

 // The server answers 202 while a thumbnail is still being made, which the
 // browser reports as a load error. Retrying is what makes them appear on a
 // slow machine; giving up on the first failure left every card blank.
 const THUMB_RETRY_DELAYS = [1500, 4000, 9000, 20000];

 function pad2(value) {
  const text = String(value);
  return text.length < 2 ? '0' + text : text;
 }

 function episodeCode(video) {
  if (video.season == null || video.episode == null) return '';
  return 'S' + String(video.season).padStart(2, '0') +
     'E' + String(video.episode).padStart(2, '0');
 }

 function compareByEpisode(a, b) {
  if ((a.season || 0) !== (b.season || 0)) return (a.season || 0) - (b.season || 0);
  if ((a.episode || 0) !== (b.episode || 0)) return (a.episode || 0) - (b.episode || 0);
  return (a.filename || '').localeCompare(b.filename || '', undefined, { numeric: true });
 }

 function compareByName(a, b) {
  // Episodes share a series title, so fall back to season/episode numbers.
  const byTitle = (a.title || a.name || '').localeCompare(b.title || b.name || '', undefined,
   { numeric: true, sensitivity: 'base' });
  if (byTitle !== 0) return byTitle;
  return compareByEpisode(a, b);
 }

 function normalizeText(value) {
  let text = String(value == null ? '' : value).toLowerCase();
  // normalize is Chrome 34+, but a missing one must not break search.
  if (typeof text.normalize === 'function') {
   text = text.normalize('NFD').replace(COMBINING_MARKS, '');
  }
  return text.replace(PUNCTUATION, ' ').trim();
 }

 // s2e3, S02E03 and 2x03 all mean the same episode.
 function canonicalToken(token) {
  const match = EPISODE_TOKEN.exec(token);
  return match ? 's' + pad2(match[1]) + 'e' + pad2(match[2]) : token;
 }

 function buildQuery(query) {
  const text = normalizeText(query);
  // Single letters match nearly every title, so they only count run
  // together: "s.h.i.e.l.d" is a word, not six conditions.
  const tokens = text ? text.split(' ').map(canonicalToken)
   .filter(token => token.length > 1) : [];
  return { tokens: tokens, flat: text.split(' ').join('') };
 }

 function matchesSearch(video, query) {
  const haystack = video.searchText || '';
  const flat = video.searchFlat || '';
  if (query.tokens.length) {
   let every = true;
   for (let i = 0; i < query.tokens.length; i++) {
    const token = query.tokens[i];
    if (haystack.indexOf(token) === -1 && flat.indexOf(token) === -1) {
     every = false;
     break;
    }
   }
   if (every) return true;
  }
  // Nothing left to match on when every word was a single letter.
  return !query.tokens.length && !!query.flat && flat.indexOf(query.flat) !== -1;
 }

 function indexForSearch(videos) {
  videos.forEach(video => {
   const parts = [video.title, video.episode_title, video.name,
    video.filename, video.folder];
   if (video.season != null && video.episode != null) {
    parts.push('s' + pad2(video.season) + 'e' + pad2(video.episode));
    parts.push(video.season + 'x' + pad2(video.episode));
   }
   if (video.year) parts.push(video.year);
   video.searchText = normalizeText(parts.join(' '));
   // "S.H.I.E.L.D." becomes "s h i e l d", which the word "shield" cannot
   // match, so keep a run-together copy as well - the same trick
   // series_key() uses on the server to group that show.
   video.searchFlat = video.searchText.split(' ').join('');
  });
  return videos;
 }

 function humanSize(bytes) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = bytes || 0;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
   value /= 1024;
   unit += 1;
  }
  return value.toFixed(1) + ' ' + units[unit];
 }

 // Without an episode name, repeating the show title on every row says
 // nothing; the number at least identifies the episode.
 function episodeHeading(video) {
  if (video.episode_title) return video.episode_title;
  if (video.episode != null) return 'Episode ' + video.episode;
  return video.title || video.name;
 }

 function artworkShape(video, inSeries) {
  if (inSeries || (video.episode != null && video.series_id)) return 'still';
  return video.has_poster ? 'poster' : 'still';
 }

 function score(video) {
  let value = 0;
  if (video.has_backdrop) value += 4;
  if (video.has_poster) value += 3;
  if (video.imdb_rating != null) value += video.imdb_rating / 4;
  else if (video.rating != null) value += video.rating / 5;
  if (video.episode_title) value += 1;
  return value;
 }

 function createLibraryView(deps) {
  const {
   state, el, cardTemplate, $, $$, api, minResume,
   getJSON, postJSON, withViewer, viewerPayload,
   formatDate, formatTime, showToast, openVideo, syncUrl
  } = deps;
  const announce = deps.announce || function () {};
  const glidePill = deps.glidePill || function () {};

  let thumbObserver = null;
  let thumbFallbackTimer = null;
  state.external = state.external || [];
  state.externalSig = state.externalSig || '';

  // --- Sorting & grouping --------------------------------------------

  function sortVideos(list) {
   const sorted = list.slice();
   switch (state.sort) {
    case 'name':
     sorted.sort(compareByName);
     break;
    case 'size':
     sorted.sort((a, b) => b.size - a.size);
     break;
    case 'folder':
     sorted.sort((a, b) =>
      (a.folder || '').localeCompare(b.folder || '', undefined, { numeric: true }) ||
      compareByName(a, b));
     break;
    default:
     sorted.sort((a, b) => b.modified_ts - a.modified_ts);
   }
   return sorted;
  }

  // Series are derived on the client so the payload stays a flat list.
  function groupIntoSeries(videos) {
   const series = new Map();
   videos.forEach(video => {
    if (!video.series_id) return;
    let group = series.get(video.series_id);
    if (!group) {
     group = {
      isSeries: true,
      id: video.series_id,
      title: video.title || video.name,
      category: video.category,
      episodes: [],
      seasons: {},
      newestTs: 0,
      size: 0
     };
     series.set(video.series_id, group);
    }
    group.episodes.push(video);
    if (video.season != null) group.seasons[video.season] = true;
    if (video.modified_ts > group.newestTs) {
     group.newestTs = video.modified_ts;
     group.newest = video;
    }
    group.size += video.size || 0;
   });
   return series;
  }

  function seriesById(id) {
   return groupIntoSeries(state.videos).get(id) || null;
  }

  // A series is sorted as if it were a single item with the newest episode's date.
  function buildEntries(videos) {
   const series = groupIntoSeries(videos);
   const seen = new Set();
   const entries = [];
   videos.forEach(video => {
    if (!video.series_id) {
     entries.push(video);
     return;
    }
    if (seen.has(video.series_id)) return;
    seen.add(video.series_id);
    const group = series.get(video.series_id);
    group.modified_ts = group.newestTs;
    group.name = group.title;
    entries.push(group);
   });
   return entries;
  }

  function categoryCounts() {
   const counts = { shows: 0, anime: 0, movies: 0, unrecognized: 0 };
   state.videos.concat(state.external).forEach(video => {
    if (counts[video.category] != null) counts[video.category] += 1;
   });
   return counts;
  }

  // --- Extension library items, shown inside their own category ------
  const EXT_CATEGORY = { movie: 'movies', movies: 'movies', film: 'movies', anime: 'anime' };

  function setExternal(items) {
   const list = (items || []).map(item => ({
    isExternal: true,
    id: 'ext:' + item.ext_id + ':' + item.item_id,
    name: item.title || item.item_id,
    source: item.ext_name || item.ext_id,
    href: '/extensions?ext=' + encodeURIComponent(item.ext_id) + '&item=' + encodeURIComponent(item.item_id) + '&from=home',
    poster: item.poster_url || '',
    category: EXT_CATEGORY[String(item.media_type || '').toLowerCase()] || 'shows',
    modified_ts: item.added_at || 0,
    watched_count: Number(item.watched_count || 0),
    total_episodes: Number(item.total_episodes || 0)
   }));
   const sig = list.map(entry =>
    entry.id + entry.category + entry.poster + ':' + entry.watched_count + '/' + entry.total_episodes
   ).join('|');
   const first = !state.externalLoaded;
   state.externalLoaded = true;
   if (sig === state.externalSig && !first) return;
   state.externalSig = sig;
   state.external = list;
   renderCategoryChips();
   if (!state.seriesId && !state.detailId) applyFilters();
  }

  // External items have no watch state or genres, so those filters leave them out.
  function withExternal(entries, category, query) {
   if (state.watch !== 'all' || state.genre !== 'all') return entries;
   const needle = query ? normalizeText(query) : '';
   const extra = state.external.filter(item =>
    (category === 'all' || item.category === category) &&
    (!needle || normalizeText(item.name).indexOf(needle) !== -1));
   if (!extra.length) return entries;
   const merged = entries.concat(extra);
   if (state.sort === 'name') merged.sort(compareByName);
   else if (state.sort !== 'size' && state.sort !== 'folder') merged.sort((a, b) => b.modified_ts - a.modified_ts);
   return merged;
  }

  function buildExternalCard(entry) {
   const card = cardTemplate.content.firstElementChild.cloneNode(true);
   card.dataset.extHref = entry.href;
   card.classList.add('shape-poster');
   card.setAttribute('aria-label', 'Open ' + entry.name + ', external from ' + entry.source);
   card.title = entry.name;
   $('.card-title', card).textContent = entry.name;
   const letter = $('.card-letter', card);
   letter.textContent = (entry.name || '?').charAt(0).toUpperCase();
   const sub = $('.card-subtitle', card);
   sub.textContent = entry.source;
   sub.classList.remove('hidden');
   const meta = $('.card-meta', card);
   if (entry.total_episodes > 0) {
    const label = entry.watched_count > 0
     ? entry.watched_count + ' / ' + entry.total_episodes + ' watched'
     : entry.total_episodes + (entry.total_episodes === 1 ? ' episode' : ' episodes');
    meta.replaceChildren(document.createTextNode(label));
    meta.classList.remove('hidden');
    if (entry.watched_count > 0) {
     applyProgressBar(card, Math.min(1, entry.watched_count / entry.total_episodes));
    }
    const status = $('.card-status', card);
    if (status && entry.watched_count >= entry.total_episodes) {
     status.textContent = '\u2713 Watched';
     status.classList.remove('hidden');
     status.classList.add('is-watched');
    }
   } else {
    meta.classList.add('hidden');
   }
   const badge = document.createElement('span');
   badge.className = 'card-external';
   badge.textContent = 'External';
   $('.card-thumb', card).appendChild(badge);
   const img = $('.thumb-img', card);
   if (entry.poster) {
    img.addEventListener('load', () => {
     img.classList.add('loaded');
     letter.classList.add('hidden');
    }, { once: true });
    img.src = entry.poster;
   }
   return card;
  }

  function cardFor(entry, episodeStyle) {
   if (entry.isExternal) return buildExternalCard(entry);
   return entry.isSeries ? buildSeriesCard(entry) : buildCard(entry, episodeStyle);
  }

  function renderCategoryChips() {
   const counts = categoryCounts();
   // A section with nothing in it is a dead end, so it is not offered.
   $$('.nav-link', el.mainNav).forEach(link => {
    const key = link.dataset.category;
    if (!key) return;
    link.classList.toggle('hidden', key !== 'all' && !counts[key]);
   });
   // The Extensions page shows the same section tabs as this header.
   try {
    sessionStorage.setItem('lj_nav', JSON.stringify(Object.keys(counts).filter(key => counts[key])));
   } catch (err) { /* private mode */ }
   // A deep link may name a section only extension titles fill, so wait for them.
   if (!counts[state.category] && state.category !== 'all' && state.externalLoaded) {
    state.category = 'all';
   }
   syncNav();
  }

  // --- Browsing filters ----------------------------------------------

  function watchStateOf(video) {
   const entry = state.progress[video.id];
   if (!entry) return 'unwatched';
   if (entry.finished) return 'watched';
   return entry.position > minResume ? 'started' : 'unwatched';
  }

  function genreList() {
   const counts = {};
   state.videos.forEach(video => {
    (video.genres || []).forEach(name => {
     counts[name] = (counts[name] || 0) + 1;
    });
   });
   return Object.keys(counts)
    .sort((a, b) => counts[b] - counts[a] || a.localeCompare(b))
    .slice(0, 20);
  }

  function renderGenreFilter() {
   const genres = genreList();
   // Nothing to choose between when the library has no metadata.
   el.genreControl.classList.toggle('hidden', genres.length < 2);
   if (genres.indexOf(state.genre) === -1) state.genre = 'all';

   const select = el.genreSelect;
   select.replaceChildren();
   const all = document.createElement('option');
   all.value = 'all';
   all.textContent = 'All genres';
   select.appendChild(all);
   genres.forEach(name => {
    const option = document.createElement('option');
    option.value = name;
    option.textContent = name;
    select.appendChild(option);
   });
   select.value = state.genre;
  }

  function applyFilters() {
   let list = state.videos;

   if (state.seriesId) {
    list = list.filter(video => video.series_id === state.seriesId);
    if (state.season !== 'all') {
     list = list.filter(video => String(video.season) === state.season);
    }
    state.filtered = list.slice().sort(compareByEpisode);
    state.entries = state.filtered;
    // The series page draws its own episode rows; the card grid would be a
    // second, worse copy of the same list.
    el.grid.classList.add('hidden');
    el.rails.classList.add('hidden');
    el.libraryHeader.classList.add('hidden');
    if (el.activeFilterBar) el.activeFilterBar.classList.add('hidden');
    el.continueSection.classList.add('hidden');
    el.hero.classList.add('hidden');
    syncTopbar();
    renderEpisodes();
    return;
   }

   if (state.detailId) {
    state.filtered = list.filter(video => video.id === state.detailId);
    state.entries = state.filtered;
    el.grid.classList.add('hidden');
    el.rails.classList.add('hidden');
    el.libraryHeader.classList.add('hidden');
    if (el.activeFilterBar) el.activeFilterBar.classList.add('hidden');
    el.continueSection.classList.add('hidden');
    el.hero.classList.add('hidden');
    el.seasonChips.classList.add('hidden');
    el.episodeSection.classList.add('hidden');
    syncTopbar();
    return;
   }

   if (state.category !== 'all') {
    list = list.filter(video => video.category === state.category);
   }

   if (state.watch !== 'all') {
    list = list.filter(video => watchStateOf(video) === state.watch);
   }

   if (state.genre !== 'all') {
    list = list.filter(video => (video.genres || []).indexOf(state.genre) !== -1);
   }

   if (state.query) {
    const query = buildQuery(state.query);
    if (query.tokens.length || query.flat) {
     list = list.filter(video => matchesSearch(video, query));
    }
   }

   state.filtered = sortVideos(list);
   // Searching is a hunt for one file, so show episodes rather than series.
   state.entries = withExternal(state.query ? state.filtered : buildEntries(state.filtered),
    state.category, state.query);
   if (el.searchBox) el.searchBox.classList.remove('is-busy');
   if (el.searchClear) el.searchClear.classList.toggle('hidden', !state.query);
   if (el.searchBadge) {
    if (state.query) {
     const n = state.filtered.length;
     el.searchBadge.textContent = n + (n === 1 ? ' item' : ' items');
     el.searchBadge.classList.remove('hidden');
     if (el.searchBox) el.searchBox.classList.add('has-search');
     announce('Showing ' + n + (n === 1 ? ' result' : ' results') + ' for ' + state.query);
    } else {
     el.searchBadge.textContent = '';
     el.searchBadge.classList.add('hidden');
     if (el.searchBox) el.searchBox.classList.remove('has-search');
    }
   }
   renderHome();
   renderGrid();
   renderActiveFilterBar();
  }

  function renderActiveFilterBar() {
   if (!el.activeFilterBar || !el.activeFilterSummary) return;
   const hasFilter = !!(state.query || state.watch !== 'all' || state.genre !== 'all');
   if (!hasFilter || state.seriesId || state.detailId || isHomeView()) {
    el.activeFilterBar.classList.add('hidden');
    return;
   }
   const n = state.entries.length;
   const parts = ['Showing ' + n + (n === 1 ? ' result' : ' results')];
   if (state.query) parts.push('for "' + state.query + '"');
   const tags = [];
   const catLabels = { shows: 'Shows', anime: 'Anime', movies: 'Films', unrecognized: 'Unrecognized' };
   if (state.category !== 'all' && catLabels[state.category]) tags.push(catLabels[state.category]);
   const watchLabels = { unwatched: 'Unwatched', started: 'In progress', watched: 'Watched' };
   if (state.watch !== 'all' && watchLabels[state.watch]) tags.push(watchLabels[state.watch]);
   if (state.genre !== 'all') tags.push(state.genre);
   if (tags.length) parts.push('\u2022 ' + tags.join(' \u00b7 '));
   el.activeFilterSummary.textContent = parts.join(' ');
   el.activeFilterBar.classList.remove('hidden');
  }

    /* The home view is a hero plus one rail per category. A flat grid is the
     * right answer once you have filtered or searched, but as a front page it
     * is a file browser rather than a library.
     */
  function isHomeView() {
   return !state.seriesId && !state.detailId && !state.query && state.category === 'all'
    && state.watch === 'all' && state.genre === 'all';
  }

  function renderHome() {
   const home = isHomeView() && (state.videos.length > 0 || state.external.length > 0);
   el.rails.classList.toggle('hidden', !home);
   el.grid.classList.toggle('hidden', home);
   // On home the hero is the heading and there is nothing to filter yet,
   // so the whole browse toolbar stays out of the way.
   el.libraryHeader.classList.toggle('hidden', home);
   renderContinueWatching();
   if (!home) {
    el.hero.classList.add('hidden');
    el.rails.replaceChildren();
    syncTopbar();
    // Still fetches the extension library, which category pages also show.
    if (deps.onHome) deps.onHome(el.rails);
    return;
   }

   const pool = suggestionPool();
   const featured = renderHero(pool);
   syncTopbar();

   const fragment = document.createDocumentFragment();
   // The hero used to rank eight candidates and throw seven away, which made
   // its one slot look like the whole idea. They go here instead.
   // Suggestions only earn a rail for what the category rails below do not show.
   const shown = new Set();
   RAILS.forEach(rail => {
    buildEntries(sortVideos(state.videos.filter(video => video.category === rail.category)))
     .slice(0, RAIL_LIMIT).forEach(entry => shown.add(entry.id));
   });
   const rest = buildRail({
    label: pool.rewatch ? 'Watch again' : 'Start something new',
    entries: suggestionEntries(pool, featured).filter(entry => !shown.has(entry.id))
   });
   if (rest) fragment.appendChild(rest);
   RAILS.forEach(rail => {
    const section = buildRail(rail);
    if (section) fragment.appendChild(section);
   });
   el.rails.replaceChildren(fragment);
   if (deps.onHome) deps.onHome(el.rails);
   ensureThumbnailsRequested();
  }

  function suggestionPool() {
   // Judged per show, not per episode. Counting only the episode meant a
   // series you were three episodes into could still be offered as something
   // new, via an episode you had not reached yet.
   const groups = {};
   state.videos.forEach(video => {
    const key = video.series_id || video.id;
    const group = groups[key] || (groups[key] = { total: 0, started: 0, done: 0 });
    group.total += 1;
    const entry = state.progress[video.id];
    if (!entry) return;
    if (entry.finished) group.done += 1;
    if (entry.finished || entry.position > minResume) group.started += 1;
   });

   // One candidate per show, so a long series cannot flood the list.
   const seen = {};
   const fresh = [];
   const again = [];
   sortVideos(state.videos).forEach(video => {
    const key = video.series_id || video.id;
    if (seen[key]) return;
    const group = groups[key];
    if (!group.started) {
     seen[key] = true;
     fresh.push(video);
    } else if (group.done === group.total) {
     // Seen to the end, so Continue watching does not carry it either.
     seen[key] = true;
     again.push(video);
    }
   });

   // Anything left is part-watched and already sitting in the rail below.
   const basePool = fresh.length ? fresh : again;
   const recognized = basePool.filter(video => video.category !== 'unrecognized');
   const pool = recognized.length ? recognized : basePool;
   return {
    ranked: pool.slice().sort((a, b) => score(b) - score(a)),
    rewatch: !fresh.length
   };
  }

  let heroSlides = [];
  let heroIndex = 0;
  let heroTimer = null;
  let heroControlsBound = false;

  function stopHeroTimer() {
   if (heroTimer) {
    clearInterval(heroTimer);
    heroTimer = null;
   }
  }

  function startHeroTimer() {
   stopHeroTimer();
   if (heroSlides.length <= 1) return;
   try {
    if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
   } catch (e) {}
   heroTimer = setInterval(() => {
    if (document.hidden || el.hero.classList.contains('hidden')) return;
    if (el.hero.matches && (el.hero.matches(':hover') || el.hero.matches(':focus-within'))) return;
    showHeroSlide((heroIndex + 1) % heroSlides.length);
   }, 9000);
  }

  function buildHeroDeck(pool) {
   const ranked = pool.ranked || [];
   if (!ranked.length) return [];
   const deck = [];
   const seenKeys = {};
   const addItem = (video, tag) => {
    if (!video || deck.length >= 6) return;
    const key = video.series_id || video.id;
    if (seenKeys[key]) return;
    seenKeys[key] = true;
    deck.push({ video: video, rewatch: pool.rewatch, tag: tag });
   };
   // 1. Lead with recently added items that have artwork, then blend top-ranked picks.
   const recent = ranked.slice().sort((a, b) => (b.modified_ts || 0) - (a.modified_ts || 0));
   const recentWithArt = recent.filter(v => v.has_backdrop || v.has_poster);
   (recentWithArt.length ? recentWithArt : recent).slice(0, 2).forEach(v => addItem(v, 'recent'));
   ranked.slice(0, 12).forEach(v => addItem(v, 'top'));
   return deck;
  }

  function heroSubject(pool) {
   const deck = buildHeroDeck(pool);
   if (!deck.length) return null;
   let start = 0;
   if (deck.length > 1) {
    let prevId = '';
    try { prevId = sessionStorage.getItem('lj_hero_last') || ''; } catch (e) {}
    const seed = Math.floor(Date.now() / 60000);
    start = seed % deck.length;
    if (prevId && deck[start].video.id === prevId) {
     start = (start + 1) % deck.length;
    }
   }
   return { video: deck[start].video, rewatch: pool.rewatch, deck: deck, startIndex: start };
  }

  function firstEpisodeOf(seriesId) {
   const episodes = state.videos
    .filter(video => video.series_id === seriesId)
    .sort(compareByEpisode);
   return episodes[0];
  }

  function renderMetaLine(target, rating, parts) {
   if (!target) return;
   const frag = document.createDocumentFragment();
   const clean = (parts || []).filter(item => item !== null && item !== undefined && String(item) !== '');
   if (rating != null && rating !== '') {
    const badge = document.createElement('span');
    badge.className = 'meta-rating';
    const star = document.createElement('span');
    star.className = 'meta-star';
    star.setAttribute('aria-hidden', 'true');
    star.textContent = '\u2605';
    badge.appendChild(star);
    badge.appendChild(document.createTextNode(' ' + rating));
    frag.appendChild(badge);
    if (clean.length) frag.appendChild(document.createTextNode(' \u00b7 '));
   }
   if (clean.length) frag.appendChild(document.createTextNode(clean.join(' \u00b7 ')));
   target.replaceChildren(frag);
  }

  function paintHeroSlide(slide, idx, total) {
   const video = slide.video;
   state.heroVideoId = video.id;
   try { sessionStorage.setItem('lj_hero_last', video.id); } catch (e) {}
   el.hero.classList.remove('hidden');
   el.heroTitle.textContent = video.title || video.name;

   const rating = video.imdb_rating != null ? video.imdb_rating : video.rating;
   const bits = [];
   if (video.year) bits.push(video.year);
   if (video.category === 'anime') bits.push('Anime');
   else if (video.category === 'shows') bits.push('Show');
   else if (video.category === 'movies') bits.push('Film');
   if (video.extension) bits.push(String(video.extension).toUpperCase());
   renderMetaLine(el.heroMeta, rating, bits);

   el.heroPlot.textContent = '';
   loadHeroPlot(video);

   const target = video.series_id ? firstEpisodeOf(video.series_id) : video;
   el.heroPlay.textContent = '\u25b6  Play';
   el.heroPlay.setAttribute('aria-label', video.series_id ? 'Play first episode' : 'Play');
   el.heroPlay.onclick = () => openVideo(target.id);

   el.heroBrowse.classList.toggle('hidden', !video.series_id && video.category !== 'movies');
   el.heroBrowse.textContent = video.series_id ? 'Episodes' : 'Details';
   el.heroBrowse.onclick = () => video.series_id
    ? openSeries(video.series_id)
    : openMovie(video.id);

   // Full-bleed Stitch Hero: let widescreen backdrop shine unobstructed;
   // show portrait poster card only when no widescreen backdrop exists.
   if (video.has_poster && !video.has_backdrop) {
    el.heroPoster.classList.remove('hidden');
    setImage(el.heroPosterImg,
        api.artwork + '?id=' + encodeURIComponent(video.id) + '&w=480');
   } else {
    el.heroPoster.classList.add('hidden');
   }

   const src = video.has_backdrop
    ? api.artwork + '?id=' + encodeURIComponent(video.id) + '&kind=backdrop&w=1280'
    : api.thumbnail + '?id=' + encodeURIComponent(video.id);
   setImage(el.heroImage, src);

   const dotsHost = document.getElementById('hero-dots');
   if (dotsHost) {
    const dots = $$('.hero-dot', dotsHost);
    dots.forEach((d, i) => {
     d.classList.toggle('is-active', i === idx);
     d.setAttribute('aria-selected', i === idx ? 'true' : 'false');
    });
   }
  }

  function showHeroSlide(index) {
   if (!heroSlides.length) return;
   heroIndex = ((index % heroSlides.length) + heroSlides.length) % heroSlides.length;
   paintHeroSlide(heroSlides[heroIndex], heroIndex, heroSlides.length);
  }

  function bindHeroControls() {
   if (heroControlsBound) return;
   heroControlsBound = true;
   const prev = document.getElementById('hero-prev');
   const next = document.getElementById('hero-next');
   if (prev) prev.addEventListener('click', () => { showHeroSlide(heroIndex - 1); startHeroTimer(); });
   if (next) next.addEventListener('click', () => { showHeroSlide(heroIndex + 1); startHeroTimer(); });
  }

  function renderHero(pool) {
   const subject = heroSubject(pool);
   if (!subject) {
    stopHeroTimer();
    heroSlides = [];
    state.heroVideoId = '';
    el.hero.classList.add('hidden');
    return null;
   }

   bindHeroControls();
   heroSlides = subject.deck || [{ video: subject.video, rewatch: subject.rewatch }];
   heroIndex = subject.startIndex || 0;
   const multi = heroSlides.length > 1;
   const prev = document.getElementById('hero-prev');
   const next = document.getElementById('hero-next');
   const bar = document.getElementById('hero-carousel-bar');
   const dotsHost = document.getElementById('hero-dots');
   if (prev) prev.classList.toggle('hidden', !multi);
   if (next) next.classList.toggle('hidden', !multi);
   if (bar) bar.classList.toggle('hidden', !multi);
   if (dotsHost) {
    dotsHost.replaceChildren();
    if (multi) {
     heroSlides.forEach((s, idx) => {
      const dot = document.createElement('button');
      dot.type = 'button';
      dot.className = 'hero-dot' + (idx === heroIndex ? ' is-active' : '');
      dot.setAttribute('role', 'tab');
      dot.setAttribute('aria-label', 'Featured slide ' + (idx + 1) + ': ' + (s.video.title || s.video.name || ''));
      dot.setAttribute('aria-selected', idx === heroIndex ? 'true' : 'false');
      dot.addEventListener('click', () => { showHeroSlide(idx); startHeroTimer(); });
      dotsHost.appendChild(dot);
     });
    }
   }

   paintHeroSlide(heroSlides[heroIndex], heroIndex, heroSlides.length);
   startHeroTimer();
   return heroSlides[heroIndex].video;
  }

  async function loadHeroPlot(video) {
   try {
    const data = await getJSON(api.details + '?id=' + encodeURIComponent(video.id));
    const meta = (data && data.metadata) || {};
    const plot = meta.series_plot || meta.plot || '';
    // The library may have moved on while this was in flight.
    if (state.heroVideoId === video.id) {
     el.heroPlot.textContent = plot;
    }
   } catch (err) {
    // No plot is not worth a message.
   }
  }

    /* The pool holds one episode per show, so a series card built from it alone
     * would claim the show had a single episode. The counts come from the whole
     * library instead.
     */
  function suggestionEntries(pool, featured) {
   const series = groupIntoSeries(state.videos);
   const skip = featured ? (featured.series_id || featured.id) : null;
   const entries = [];
   pool.ranked.forEach(video => {
    const key = video.series_id || video.id;
    if (key === skip) return;
    if (!video.series_id) {
     entries.push(video);
     return;
    }
    const group = series.get(video.series_id);
    if (!group) return;
    group.name = group.title;
    group.modified_ts = group.newestTs;
    entries.push(group);
   });
   return entries;
  }

  function buildRail(spec) {
   let entries = spec.entries;
   if (!entries) {
    const list = state.videos.filter(video => video.category === spec.category);
    entries = withExternal(buildEntries(sortVideos(list)), spec.category, '');
   }
   entries = entries.slice(0, RAIL_LIMIT);
   if (!entries.length) return null;

   const section = document.createElement('section');
   section.className = 'rail-section';

   const head = document.createElement('div');
   head.className = 'rail-head';
   const heading = document.createElement('h2');
   heading.className = 'rail-title';
   heading.textContent = spec.label;
   head.appendChild(heading);

   // Only a category rail has a full page to send you to.
   if (spec.category) {
    const more = document.createElement('button');
    more.type = 'button';
    more.className = 'rail-more';
    more.textContent = 'See all';
    more.addEventListener('click', () => selectCategory(spec.category));
    head.appendChild(more);
   }
   section.appendChild(head);

   const row = document.createElement('div');
   row.className = 'rail';
   row.setAttribute('role', 'list');
   entries.forEach(entry => {
    const card = cardFor(entry, false);
    card.classList.add('rail-card');
    row.appendChild(card);
   });
   section.appendChild(row);
   return section;
  }

  function syncTopbar() {
   const hasHero = !el.hero.classList.contains('hidden');
   document.body.classList.toggle('no-hero', !hasHero);
   document.body.classList.toggle('at-top', hasHero && window.pageYOffset < 40);
  }

  function selectCategory(key) {
   const hadDetail = !!(state.seriesId || state.detailId);
   state.category = key;
   state.query = '';
   el.searchInput.value = '';
   if (hadDetail) closeSeries(true);
   syncNav();
   if (syncUrl) syncUrl('replace');
   if (hadDetail) {
    window.scrollTo(0, 0);
    focusFirstCard();
    return;
   }
   // Two frames let the nav pill start its glide on the compositor before
   // the section re-render occupies the main thread; the new content fades in.
   const token = (selectCategory.token || 0) + 1;
   selectCategory.token = token;
   requestAnimationFrame(() => requestAnimationFrame(() => {
    if (selectCategory.token !== token) return;
    applyFilters();
    // The filter header was hidden on Home, so its pill must be measured again.
    if (el.watchChips) glidePill(el.watchChips, $('.chip.active', el.watchChips), true);
    window.scrollTo(0, 0);
    el.library.classList.remove('is-handoff');
    void el.library.offsetWidth;
    el.library.classList.add('is-handoff');
    focusFirstCard();
   }));
  }

  function syncNav() {
   const inDetail = !!(state.seriesId || state.detailId);
   let activeLink = null;
   $$('.nav-link', el.mainNav).forEach(link => {
    if (!link.dataset.category) return;
    const on = !inDetail && link.dataset.category === state.category;
    link.classList.toggle('active', on);
    if (on) {
     link.setAttribute('aria-current', 'page');
     activeLink = link;
    } else {
     link.removeAttribute('aria-current');
    }
   });
   glidePill(el.mainNav, activeLink);
   const label = { all: 'Media Library', shows: 'Shows', anime: 'Anime',
           movies: 'Films', unrecognized: 'Unrecognized' }[state.category] || 'Media Library';
   if (!inDetail) el.sectionTitle.textContent = label;
  }

  // --- Series & Film detail view -------------------------------------

  function findVideoById(videoId) {
   for (let i = 0; i < state.videos.length; i++) {
    if (state.videos[i].id === videoId) return state.videos[i];
   }
   return null;
  }

  function openMovie(videoId, skipHistory) {
   const video = findVideoById(videoId);
   if (!video) return false;
   if (!state.seriesId && !state.detailId) {
    state.libraryScrollY = window.pageYOffset || document.documentElement.scrollTop || 0;
   }
   const entering = state.detailId !== videoId;
   state.seriesId = null;
   state.season = 'all';
   state.seriesData = null;
   state.detailId = videoId;
   state.detailData = null;
   if (!skipHistory && syncUrl) {
    syncUrl(entering ? 'push' : 'replace', { view: 'FILM', videoId: videoId });
   }
   renderMovieHeader(video);
   applyFilters();
   loadMovieDetails(videoId, video);
   window.scrollTo(0, 0);
   return true;
  }

  function openSeries(seriesId, skipHistory, season) {
   const group = seriesById(seriesId);
   if (!group) return false;
   if (!state.seriesId && !state.detailId) {
    state.libraryScrollY = window.pageYOffset || document.documentElement.scrollTop || 0;
   }
   const entering = state.seriesId !== seriesId;
   state.detailId = null;
   state.detailData = null;
   state.seriesId = seriesId;
   state.season = season || 'all';
   state.seriesData = null;
   if (!skipHistory && syncUrl) {
    syncUrl(entering ? 'push' : 'replace', { view: 'SERIES', seriesId: seriesId });
   }
   const commit = () => {
    renderSeriesHeader(group);
    applyFilters();
    window.scrollTo(0, 0);
   };
   const vt = document.startViewTransition;
   if (entering && typeof vt === 'function' && !(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches)) {
    const html = document.documentElement;
    html.classList.remove('vt-back');
    html.classList.add('vt-forward');
    const t = vt.call(document, commit);
    if (t && t.ready) { t.ready.catch(() => {}); }
    if (t && t.finished) { t.finished.catch(() => {}).finally(() => html.classList.remove('vt-forward')); }
   } else {
    commit();
   }
   loadSeries(seriesId);
   return true;
  }

  function closeSeries(skipHistory) {
   if (!state.seriesId && !state.detailId) return false;
   const inHistory = window.history && history.state && history.state.pushed === true &&
    (history.state.view === 'SERIES' || history.state.view === 'FILM');
   state.seriesId = null;
   state.season = 'all';
   state.seriesData = null;
   state.detailId = null;
   state.detailData = null;
   const commit = () => {
    renderSeriesHeader(null);
    applyFilters();
   };
   const vt = document.startViewTransition;
   if (typeof vt === 'function' && !(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches)) {
    const html = document.documentElement;
    html.classList.remove('vt-forward');
    html.classList.add('vt-back');
    const t = vt.call(document, commit);
    if (t && t.ready) { t.ready.catch(() => {}); }
    if (t && t.finished) { t.finished.catch(() => {}).finally(() => html.classList.remove('vt-back')); }
   } else {
    commit();
   }
   if (!skipHistory) {
    if (inHistory && history.back) {
     history.back();
    } else if (syncUrl) {
     syncUrl('replace');
    }
    const y = state.libraryScrollY || 0;
    requestAnimationFrame(() => window.scrollTo(0, y));
   }
   return true;
  }

    /* One request for the whole page: the plot of every episode, the cast and
     * which artwork exists. Asking per row would be one request per episode.
     */
  async function loadSeries(seriesId) {
   try {
    const data = await getJSON(withViewer(api.series + '?id=' + encodeURIComponent(seriesId)));
    if (state.seriesId !== seriesId) return;
    state.seriesData = data;
    renderSeriesHero(data);
    renderEpisodes();
    renderCast(data.cast || []);
   } catch (err) {
    // The episode rows still work from the library listing alone.
    renderEpisodes();
   }
  }

  function renderSeriesHero(data) {
   el.seriesHero.classList.remove('hidden');
   el.seriesTitle.textContent = data.title || '';

   const bits = [];
   const rating = data.imdb_rating != null ? data.imdb_rating : data.rating;
   if (data.year) bits.push(data.year);
   const seasons = {};
   (data.episodes || []).forEach(ep => { seasons[ep.season] = true; });
   const seasonCount = Object.keys(seasons).length;
   if (seasonCount > 1) bits.push(seasonCount + ' seasons');
   const count = (data.episodes || []).length;
   bits.push(count + (count === 1 ? ' episode' : ' episodes'));
   if (data.genres && data.genres.length) bits.push(data.genres.slice(0, 3).join(', '));
   renderMetaLine(el.seriesMeta, rating, bits);
   el.seriesSummary.textContent = data.plot || '';

   syncSeriesPlay(data.episodes || []);
   bindMoreMenu(() => {
    const episodes = (state.seriesData && state.seriesData.episodes) || [];
    const scoped = state.season === 'all'
     ? episodes : episodes.filter(row => String(row.season) === state.season);
    const scope = state.season === 'all' ? 'all' : 'season';
    const actions = [
     { label: 'Mark ' + scope + ' watched', run: () => bulkMark(scoped, true) },
     { label: 'Mark ' + scope + ' unwatched', run: () => bulkMark(scoped, false) }
    ];
    if (deps.openIdentify && episodes.length && (state.allowViewerIdentify || state.isAdmin)) {
     actions.push({
      label: state.isAdmin ? 'Fix match' : 'Suggest edit',
      run: () => deps.openIdentify(episodes[0].id, el.seriesMoreBtn)
     });
    }
    return actions;
   });
   bindTrackers(state.seriesId, data.category || 'shows', data.title || '');

   if (data.poster_id) {
    setImage(el.seriesPosterImg,
        api.artwork + '?id=' + encodeURIComponent(data.poster_id) + '&w=480');
    el.seriesPoster.classList.remove('hidden');
   } else {
    el.seriesPoster.classList.add('hidden');
   }

   const backdrop = data.backdrop_id
    ? api.artwork + '?id=' + encodeURIComponent(data.backdrop_id) + '&kind=backdrop&w=960'
    : (count ? api.thumbnail + '?id=' + encodeURIComponent(data.episodes[0].id) : '');
   if (backdrop) setImage(el.seriesBackdrop, backdrop);
  }

  function renderMovieMetaLine(source) {
   const bits = [];
   const rating = source.imdb_rating != null ? source.imdb_rating : source.rating;
   if (source.year) bits.push(source.year);
   if (source.runtime) bits.push(source.runtime + ' min');
   if (source.genres && source.genres.length) bits.push(source.genres.slice(0, 3).join(', '));
   if (!bits.length && rating == null) {
    if (source.size_human) bits.push(source.size_human);
    if (source.extension) bits.push(String(source.extension).toUpperCase());
   }
   renderMetaLine(el.seriesMeta, rating, bits);
  }

  function syncMoviePlay(video, progressRow) {
   const entry = progressRow || state.progress[video.id] || {};
   const pos = entry.position || 0;
   const fin = !!entry.finished;
   el.seriesPlay.textContent = (pos > minResume && !fin) ? '\u25b6  Resume' : '\u25b6  Play';
   el.seriesPlay.onclick = () => openVideo(video.id);
  }

  function renderMovieHeader(video) {
   el.seasonChips.classList.add('hidden');
   el.episodeSection.classList.add('hidden');
   el.castSection.classList.add('hidden');
   el.episodeList.replaceChildren();
   el.castRow.replaceChildren();
   syncNav();

   el.seriesHero.classList.remove('hidden');
   el.seriesTitle.textContent = video.title || video.name || '';
   renderMovieMetaLine(video);
   el.seriesSummary.textContent = '';
   el.seriesSummary.classList.remove('is-empty');
   syncMoviePlay(video, null);
   bindMoreMenu(() => {
    const watched = watchStateOf(video) === 'watched';
    const row = { id: video.id, duration: (state.progress[video.id] || {}).duration || 0 };
    const actions = [
     { label: watched ? 'Mark as unwatched' : 'Mark as watched', run: () => bulkMark([row], !watched) }
    ];
    if (deps.openIdentify && (state.allowViewerIdentify || state.isAdmin)) {
     actions.push({
      label: state.isAdmin ? 'Fix match' : 'Suggest edit',
      run: () => deps.openIdentify(video.id, el.seriesMoreBtn)
     });
    }
    return actions;
   });
   bindTrackers(video.id, video.category || 'movies', video.title || video.name || '');

   if (video.has_poster) {
    setImage(el.seriesPosterImg, api.artwork + '?id=' + encodeURIComponent(video.id) + '&w=480');
    el.seriesPoster.classList.remove('hidden');
   } else {
    el.seriesPoster.classList.add('hidden');
   }
   setImage(el.seriesBackdrop,
    video.has_backdrop
     ? api.artwork + '?id=' + encodeURIComponent(video.id) + '&kind=backdrop&w=960'
     : api.thumbnail + '?id=' + encodeURIComponent(video.id));
  }

  function renderMovieHero(video, data) {
   el.seriesHero.classList.remove('hidden');
   el.seriesTitle.textContent = (data && data.title) || video.title || video.name || '';
   const merged = {
    imdb_rating: data && data.imdb_rating != null ? data.imdb_rating : video.imdb_rating,
    rating: data && data.rating != null ? data.rating : video.rating,
    year: (data && data.year) || video.year,
    runtime: (data && data.runtime) || null,
    genres: (data && data.genres && data.genres.length) ? data.genres : (video.genres || []),
    size_human: (data && data.size_human) || video.size_human,
    extension: (data && data.extension) || video.extension
   };
   renderMovieMetaLine(merged);
   const plot = (data && data.plot) || ((data && data.metadata && data.metadata.plot) || '');
   el.seriesSummary.textContent = plot || 'No synopsis available.';
   el.seriesSummary.classList.toggle('is-empty', !plot);
   syncMoviePlay(video, data);

   const posterId = (data && data.poster_id) || (video.has_poster ? video.id : '');
   if (posterId) {
    setImage(el.seriesPosterImg, api.artwork + '?id=' + encodeURIComponent(posterId) + '&w=480');
    el.seriesPoster.classList.remove('hidden');
   } else {
    el.seriesPoster.classList.add('hidden');
   }
   const backdropId = (data && data.backdrop_id) || (video.has_backdrop ? video.id : '');
   setImage(el.seriesBackdrop,
    backdropId
     ? api.artwork + '?id=' + encodeURIComponent(backdropId) + '&kind=backdrop&w=960'
     : api.thumbnail + '?id=' + encodeURIComponent(video.id));
  }

  async function loadMovieDetails(videoId, video) {
   try {
    const data = await getJSON(withViewer(api.details + '?id=' + encodeURIComponent(videoId)));
    if (state.detailId !== videoId) return;
    state.detailData = data;
    renderMovieHero(video, data);
    renderCast((data && data.cast) || []);
   } catch (err) {
    if (state.detailId === videoId) {
     el.seriesSummary.textContent = 'No synopsis available.';
     el.seriesSummary.classList.add('is-empty');
    }
   }
  }

  function refreshMovieDetail() {
   if (!state.detailId) return;
   const video = findVideoById(state.detailId);
   if (!video) {
    closeSeries(true);
    return;
   }
   syncMoviePlay(video, state.progress[video.id] || state.detailData);
  }

  function syncSeriesPlay(episodes) {
   const next = nextUnwatched(episodes || []);
   el.seriesPlay.textContent = next.resume
    ? '\u25b6  Resume ' + next.code : '\u25b6  Play ' + next.code;
   el.seriesPlay.onclick = () => openVideo(next.id);
  }

  function refreshSeriesDetail() {
   if (!state.seriesId || !state.seriesData || !Array.isArray(state.seriesData.episodes)) return;
   state.seriesData.episodes.forEach(ep => {
    const live = state.progress && state.progress[ep.id];
    if (!live) return;
    if ((live.updated_at || 0) >= (ep.updated_at || 0)) {
     ep.position = live.position || 0;
     ep.duration = live.duration || ep.duration || 0;
     ep.finished = !!live.finished;
     ep.updated_at = live.updated_at || ep.updated_at || 0;
    }
   });
   syncSeriesPlay(state.seriesData.episodes);
   renderEpisodes();
  }

  function nextUnwatched(episodes) {
   if (!episodes || !episodes.length) return { id: undefined, code: '', resume: false };
   let latestIdx = -1;
   let latestTs = 0;
   const merged = episodes.map(ep => {
    const live = (state.progress && state.progress[ep.id]) || null;
    if (live && (live.updated_at || 0) >= (ep.updated_at || 0)) {
     return {
      id: ep.id, season: ep.season, episode: ep.episode,
      finished: !!live.finished,
      position: live.position || 0,
      updated_at: live.updated_at || 0
     };
    }
    return {
     id: ep.id, season: ep.season, episode: ep.episode,
     finished: !!ep.finished,
     position: ep.position || 0,
     updated_at: ep.updated_at || 0
    };
   });

   for (let i = 0; i < merged.length; i++) {
    const m = merged[i];
    if ((m.finished || m.position > minResume) && m.updated_at > latestTs) {
     latestTs = m.updated_at;
     latestIdx = i;
    }
   }

   if (latestIdx !== -1) {
    const latest = merged[latestIdx];
    if (!latest.finished && latest.position > minResume) {
     return { id: latest.id, code: episodeCode(latest), resume: true };
    }
    for (let j = latestIdx + 1; j < merged.length; j++) {
     if (!merged[j].finished) {
      return { id: merged[j].id, code: episodeCode(merged[j]), resume: merged[j].position > minResume };
     }
    }
   }

   for (let i = 0; i < merged.length; i++) {
    const ep = merged[i];
    if (!ep.finished) {
     return { id: ep.id, code: episodeCode(ep), resume: ep.position > minResume };
    }
   }
   const first = merged[0];
   return { id: first.id, code: episodeCode(first), resume: false };
  }

  function setImage(img, src) {
   if (img.dataset.src === src && img.getAttribute('src')) return;
   img.dataset.src = src;
   img.dataset.attempt = '0';
   img.classList.remove('loaded');
   img.removeAttribute('src');
   attemptThumbnail(img, src);
  }

  function renderEpisodes() {
   const data = state.seriesData;
   el.episodeSection.classList.toggle('hidden', !state.seriesId);
   if (!state.seriesId) {
    el.episodeList.replaceChildren();
    return;
   }
   if (el.seasonChips && !el.seasonChips.classList.contains('hidden')) {
    glidePill(el.seasonChips, $('.chip.active', el.seasonChips), true);
   }

   // Fall back to the library listing when the detail call has not landed.
   const rows = data && data.episodes
    ? data.episodes
    : state.filtered.map(video => ({
      id: video.id, season: video.season, episode: video.episode,
      title: video.episode_title || '', plot: '', aired: '',
      runtime: null, position: 0, duration: 0, finished: false
     }));

   const visible = state.season === 'all'
    ? rows : rows.filter(row => String(row.season) === state.season);

   if (el.seasonEpisodeCount) {
    const n = visible.length;
    el.seasonEpisodeCount.textContent = n + (n === 1 ? ' episode' : ' episodes');
   }

   // Long anime read better as a dense list; an explicit choice is remembered.
   let saved = null;
   try { saved = localStorage.getItem('lj_ep_compact'); } catch (err) { saved = null; }
   const compact = saved === null ? visible.length > 40 : saved === '1';
   el.episodeList.classList.toggle('is-compact', compact);
   const density = document.getElementById('episode-density');
   if (density) {
    density.setAttribute('aria-pressed', compact ? 'true' : 'false');
    density.onclick = () => {
     try { localStorage.setItem('lj_ep_compact', compact ? '0' : '1'); } catch (err) { /* private mode */ }
     renderEpisodes();
     ensureThumbnailsRequested();
    };
   }

   const ui = window.LiteJelly && window.LiteJelly.seriesUi;
   const pageSize = ui ? ui.EPISODE_PAGE_SIZE : 50;
   const browserEl = document.getElementById('episode-browser') || el.episodeSection;
   const oldBar = $('.episode-range-bar', browserEl);
   if (oldBar && oldBar.parentNode) oldBar.parentNode.removeChild(oldBar);
   let slice = visible;
   const hasRanges = !!(ui && visible.length > pageSize);
   if (browserEl && browserEl.classList) browserEl.classList.toggle('has-ranges', hasRanges);
   if (hasRanges) {
    const pages = Math.ceil(visible.length / pageSize);
    const key = state.seriesId + ':' + state.season;
    if (state.epPageKey !== key) {
     state.epPageKey = key;
     const targetIdx = visible.findIndex(r => !r.finished);
     state.epPage = targetIdx >= 0 ? Math.floor(targetIdx / pageSize) : 0;
    }
    const page = Math.max(0, Math.min(pages - 1, state.epPage || 0));
    const bar = ui.createEpisodeRangeBar(visible, page, nextPage => {
     state.epPage = nextPage;
     renderEpisodes();
     ensureThumbnailsRequested();
    }, r => r.episode);
    if (bar) browserEl.insertBefore(bar, el.episodeList);
    slice = visible.slice(page * pageSize, (page + 1) * pageSize);
   }

   const fragment = document.createDocumentFragment();
   slice.forEach(row => fragment.appendChild(buildEpisodeRow(row)));
   el.episodeList.replaceChildren(fragment);
  }

  // --- Show/film hero: Trackers button and the "More" (watched state) menu ---
  let trackerSyncedFor = '';
  function bindTrackers(itemId, kind, title) {
   const button = el.seriesTrackerBtn;
   if (!button) return;
   button.classList.remove('hidden');
   const activeSeason = () => {
    if (!state.seriesId || !state.season || state.season === 'all') return null;
    const parsed = parseInt(state.season, 10);
    return isNaN(parsed) ? null : parsed;
   };
   button.onclick = () => deps.openTrackers && deps.openTrackers(itemId, kind, title, activeSeason());
   // Once per opened title; the server also rate-limits the remote calls.
   if (deps.autoTrackerSync && trackerSyncedFor !== itemId) {
    trackerSyncedFor = itemId;
    deps.autoTrackerSync(itemId, activeSeason());
   }
  }

  let moreMenu = null;

  function closeMoreMenu(focusButton) {
   if (!moreMenu) return;
   moreMenu.parentNode.removeChild(moreMenu);
   moreMenu = null;
   el.seriesMoreBtn.setAttribute('aria-expanded', 'false');
   if (focusButton) el.seriesMoreBtn.focus();
  }

  function bindMoreMenu(buildActions) {
   const button = el.seriesMoreBtn;
   if (!button) return;
   closeMoreMenu(false);
   button.classList.remove('hidden');
   button.onclick = event => {
    event.stopPropagation();
    if (moreMenu) {
     closeMoreMenu(true);
     return;
    }
    const menu = document.createElement('div');
    menu.className = 'hero-more-menu';
    menu.setAttribute('role', 'menu');
    buildActions().forEach(action => {
     const item = document.createElement('button');
     item.type = 'button';
     item.className = 'hero-more-item';
     item.setAttribute('role', 'menuitem');
     item.textContent = action.label;
     item.addEventListener('click', () => {
      closeMoreMenu(true);
      action.run();
     });
     menu.appendChild(item);
    });
    button.parentNode.appendChild(menu);
    button.setAttribute('aria-expanded', 'true');
    moreMenu = menu;
    menu.firstChild.focus();
   };
  }

  document.addEventListener('click', event => {
   if (moreMenu && !moreMenu.contains(event.target)) closeMoreMenu(false);
  });
  // Captured first so Back closes the menu instead of leaving the page.
  document.addEventListener('keydown', event => {
   if (!moreMenu) return;
   const back = event.key === 'Escape' || event.key === 'BrowserBack' || event.key === 'Backspace' ||
    event.keyCode === 10009 || event.keyCode === 461;
   if (back) {
    event.preventDefault();
    event.stopPropagation();
    closeMoreMenu(true);
    return;
   }
   if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    const items = $$('.hero-more-item', moreMenu);
    const at = items.indexOf(document.activeElement);
    const next = items[(at + (event.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length];
    event.preventDefault();
    event.stopPropagation();
    if (next) next.focus();
   }
  }, true);

  async function bulkMark(rows, finished) {
   const items = rows.map(row => ({
    id: row.id,
    duration: row.duration || (row.runtime ? row.runtime * 60 : 0)
   }));
   if (!items.length) return;
   try {
    for (let i = 0; i < items.length; i += 500) {
     const response = await postJSON(api.progressBulk,
      viewerPayload({ items: items.slice(i, i + 500), finished: finished }));
     if (!response.ok) throw new Error('HTTP ' + response.status);
    }
   } catch (err) {
    showToast('Could not update: ' + err.message, 4000);
    return;
   }
   const now = Date.now() / 1000;
   rows.forEach((row, index) => {
    const duration = items[index].duration;
    row.finished = finished;
    row.position = finished ? duration : 0;
    state.progress[row.id] = { position: row.position, duration: duration, finished: finished, updated_at: now };
   });
   if (state.seriesId) {
    renderEpisodes();
    ensureThumbnailsRequested();
    if (state.seriesData && Array.isArray(state.seriesData.episodes)) syncSeriesPlay(state.seriesData.episodes);
   } else if (state.detailId) {
    refreshMovieDetail();
   }
   const n = rows.length;
   showToast((n === 1 ? '1 item' : n + ' items') + ' marked ' + (finished ? 'watched' : 'unwatched'), 2200);
  }

  function buildEpisodeRow(row) {
   // A wrapper rather than one big button: the row carries a second control,
   // and a button may not contain another button.
   const node = document.createElement('div');
   node.className = 'episode-row';
   node.dataset.id = row.id;
   node.setAttribute('role', 'listitem');

   const main = document.createElement('button');
   main.type = 'button';
   main.className = 'episode-main';
   const code = episodeCode(row);
   const heading = (row.episode != null ? row.episode + '. ' : '')
    + (row.title || 'Episode ' + (row.episode != null ? row.episode : ''));
   main.setAttribute('aria-label', 'Play ' + (code ? code + ' ' : '') + heading);

   const still = document.createElement('span');
   still.className = 'episode-still';
   const pad = document.createElement('span');
   pad.className = 'episode-still-pad';
   still.appendChild(pad);
   const img = document.createElement('img');
   img.alt = '';
   img.decoding = 'async';
   img.dataset.src = api.thumbnail + '?id=' + encodeURIComponent(row.id);
   still.appendChild(img);

   if (row.duration && row.position > 0 && !row.finished) {
    still.appendChild(window.LiteJelly.seriesUi.createEpisodeProgressBar(row.position / row.duration));
   }
   main.appendChild(still);

   const body = document.createElement('span');
   body.className = 'episode-body';
   const title = document.createElement('span');
   title.className = 'episode-heading';
   title.textContent = heading;
   body.appendChild(title);

   if (row.plot) {
    const plot = document.createElement('span');
    plot.className = 'episode-synopsis';
    plot.textContent = row.plot;
    body.appendChild(plot);
   }

   const sub = document.createElement('span');
   sub.className = 'episode-sub';
   const subBits = [];
   if (code) subBits.push(code);
   if (row.runtime) subBits.push(row.runtime + ' min');
   else if (row.duration > 0) subBits.push(formatTime(row.duration));
   if (row.aired) subBits.push('Aired ' + formatDate(row.aired));
   sub.textContent = subBits.join(' \u00b7 ');
   body.appendChild(sub);
   main.appendChild(body);

   main.addEventListener('click', () => openVideo(row.id));
   node.appendChild(main);
   node.appendChild(watchedToggle(row));

   observeThumbnail(node, img);
   return node;
  }

  function watchedToggle(row) {
   const button = document.createElement('button');
   button.type = 'button';
   button.className = 'episode-watch';
   paintWatched(button, row);
   button.addEventListener('click', () => toggleWatched(row, button));
   return button;
  }

  function episodeWatchState(row) {
   return window.LiteJelly.seriesUi.episodeWatchState(row);
  }

  function paintWatched(button, row) {
   window.LiteJelly.seriesUi.paintWatchedButton(button, row);
  }

  async function toggleWatched(row, button) {
   const finished = !row.finished;
   // Without a real duration the store cannot tell "finished" from "at the
   // start", so fall back to the runtime the metadata gave us.
   const duration = row.duration || (row.runtime ? row.runtime * 60 : 0);
   try {
    await postJSON(api.progress, viewerPayload({
     id: row.id,
     position: finished ? duration : 0,
     duration: duration,
     finished: finished
    }));
   } catch (err) {
    showToast('Could not update: ' + err.message, 4000);
    return;
   }

   row.finished = finished;
   row.position = finished ? duration : 0;
   paintWatched(button, row);
   state.progress[row.id] = { position: row.position, duration: duration,
                finished: finished, updated_at: Date.now() / 1000 };
   const bar = $('.episode-progress', button.parentElement);
   if (bar) bar.remove();
   if (state.seriesData && Array.isArray(state.seriesData.episodes)) {
    syncSeriesPlay(state.seriesData.episodes);
   }
   showToast(finished ? 'Marked as watched' : 'Marked as unwatched', 2000);
  }

  function renderCast(cast) {
   const usable = (cast || []).filter(member => member && member.name);
   el.castSection.classList.toggle('hidden', !usable.length);
   if (!usable.length) {
    el.castRow.replaceChildren();
    return;
   }
   const fragment = document.createDocumentFragment();
   usable.forEach(member => {
    const item = document.createElement('div');
    item.className = 'cast-member';
    item.setAttribute('role', 'listitem');

    const portrait = document.createElement('div');
    portrait.className = 'cast-portrait';
    const showInitial = () => {
     const letter = document.createElement('span');
     letter.className = 'cast-letter';
     letter.textContent = (member.name || '?').charAt(0).toUpperCase();
     portrait.replaceChildren(letter);
    };
    if (member.image) {
     const img = document.createElement('img');
     img.alt = '';
     img.decoding = 'async';
     img.loading = 'lazy';
     img.src = api.image + '?h=' + encodeURIComponent(member.image) + '&w=160';
     img.addEventListener('error', showInitial);
     portrait.appendChild(img);
    } else {
     showInitial();
    }
    item.appendChild(portrait);

    const name = document.createElement('span');
    name.className = 'cast-name';
    name.textContent = member.name;
    item.appendChild(name);

    if (member.character) {
     const role = document.createElement('span');
     role.className = 'cast-role';
     role.textContent = member.character;
     item.appendChild(role);
    }
    fragment.appendChild(item);
   });
   el.castRow.replaceChildren(fragment);
  }

  function renderSeriesHeader(group) {
   el.seasonChips.classList.add('hidden');

   if (!group) {
    el.seriesHero.classList.add('hidden');
    el.episodeSection.classList.add('hidden');
    el.castSection.classList.add('hidden');
    el.episodeList.replaceChildren();
    el.castRow.replaceChildren();
    renderCategoryChips();
    syncNav();
    return;
   }

   syncNav();

   const sorted = group.episodes.slice().sort(compareByEpisode);
   const count = sorted.length;
   const watchedCount = sorted.filter(ep => state.progress[ep.id] && state.progress[ep.id].finished).length;
   el.seriesHero.classList.remove('hidden');
   el.seriesTitle.textContent = group.title || '';
   el.seriesMeta.textContent = count + (count === 1 ? ' episode' : ' episodes');
   el.seriesSummary.textContent = '';
   let sp = $('#series-progress-wrap');
   if (!sp && el.episodeSection) {
    const hl = $('.episode-head-left', el.episodeSection);
    if (hl) {
     sp = window.LiteJelly.seriesUi.createSeriesProgressWrap('series-progress-wrap');
     hl.appendChild(sp);
    }
   }
   window.LiteJelly.seriesUi.updateSeriesProgressWrap(sp, watchedCount, count);
   if (el.seriesTrackerBtn) el.seriesTrackerBtn.classList.add('hidden');
   if (el.seriesMoreBtn) el.seriesMoreBtn.classList.add('hidden');
   syncSeriesPlay(sorted);
   const lead = sorted[0] || group.newest;
   if (lead && lead.has_poster) {
    setImage(el.seriesPosterImg, api.artwork + '?id=' + encodeURIComponent(lead.id) + '&w=480');
    el.seriesPoster.classList.remove('hidden');
   } else {
    el.seriesPoster.classList.add('hidden');
   }
   if (lead) {
    setImage(el.seriesBackdrop,
     lead.has_backdrop
      ? api.artwork + '?id=' + encodeURIComponent(lead.id) + '&kind=backdrop&w=960'
      : api.thumbnail + '?id=' + encodeURIComponent(lead.id));
   }

   const seasons = Object.keys(group.seasons).map(Number).sort((a, b) => a - b);
   if (seasons.length > 0) {
    const fragment = document.createDocumentFragment();
    if (seasons.length > 1) {
     fragment.appendChild(seasonChip('all', 'All seasons'));
    }
    seasons.forEach(season => {
     const label = season === 0 ? 'Specials' : 'Season ' + season;
     const value = seasons.length === 1 ? 'all' : String(season);
     fragment.appendChild(seasonChip(value, label));
    });
    el.seasonChips.replaceChildren(fragment);
    el.seasonChips.classList.remove('hidden');
    glidePill(el.seasonChips, $('.chip.active', el.seasonChips), true);
   }
  }

  function seasonChip(value, label) {
   const chip = document.createElement('button');
   chip.type = 'button';
   chip.className = 'chip' + (state.season === value ? ' active' : '');
   chip.setAttribute('role', 'tab');
   chip.dataset.season = value;
   chip.setAttribute('aria-selected', state.season === value ? 'true' : 'false');
   chip.setAttribute('aria-pressed', state.season === value ? 'true' : 'false');
   chip.textContent = label;
   chip.addEventListener('click', () => {
    state.season = value;
    let activeChip = null;
    $$('.chip', el.seasonChips).forEach(other => {
     const on = other.dataset.season === value;
     other.classList.toggle('active', on);
     other.setAttribute('aria-selected', on ? 'true' : 'false');
     other.setAttribute('aria-pressed', on ? 'true' : 'false');
     if (on) activeChip = other;
    });
    glidePill(el.seasonChips, activeChip);
    renderEpisodes();
    if (syncUrl) syncUrl('replace', { view: 'SERIES', seriesId: state.seriesId });
   });
   return chip;
  }

  // --- Cards & thumbnails --------------------------------------------

  function focusFirstCard() {
   requestAnimationFrame(() => {
    const first = $('.card', el.grid) || $('.card', el.library);
    if (first) first.focus();
   });
  }

  function progressFraction(video) {
   const entry = state.progress[video.id];
   if (!entry || entry.finished || !entry.duration) return 0;
   return Math.min(1, Math.max(0, entry.position / entry.duration));
  }

  function applyProgressBar(card, fraction) {
   if (fraction <= 0.01) return;
   const wrap = $('.card-progress', card);
   wrap.classList.remove('hidden');
   $('.card-progress-fill', wrap).style.width = (fraction * 100).toFixed(1) + '%';
  }

  function observeThumbnail(target, img) {
   if (thumbObserver) thumbObserver.observe(target);
   else loadThumbnail(img);
  }

    /* Posters are portrait and episode stills are landscape, so the shape has
     * to follow the content. Forcing both into one box is what cropped every
     * poster to a slice, and what made a series look like the same picture
     * repeated once per episode.
     */
  function artworkUrl(video, shape) {
   // An episode's own frame identifies it; the series poster does not.
   if (shape === 'still' || !video.has_poster) {
    return api.thumbnail + '?id=' + encodeURIComponent(video.id);
   }
   return api.artwork + '?id=' + encodeURIComponent(video.id) + '&w=320';
  }

  function buildCard(video, episodeStyle) {
   const card = cardTemplate.content.firstElementChild.cloneNode(true);
   card.dataset.id = video.id;
   card.setAttribute('aria-label', 'Play ' + video.name);
   card.title = video.filename;

   // Inside a series the heading can drop the show name; anywhere else it
   // would leave "Episode 2" with no idea which show that is.
   const inSeries = episodeStyle === undefined ? !!state.seriesId : episodeStyle;
   const heading = inSeries ? episodeHeading(video) : video.name;
   $('.card-title', card).textContent = heading;
   $('.card-letter', card).textContent = (heading || '?').charAt(0).toUpperCase();
   $('.card-size', card).textContent = video.size_human || '';
   $('.card-date', card).textContent = formatDate(video.modified);

   const code = episodeCode(video);
   if (inSeries && code) {
    const sub = $('.card-subtitle', card);
    sub.textContent = code;
    sub.classList.remove('hidden');
   }

   const status = $('.card-status', card);
   if (status && watchStateOf(video) === 'watched') {
    status.textContent = '\u2713 Watched';
    status.classList.remove('hidden');
    status.classList.add('is-watched');
   }

   applyProgressBar(card, progressFraction(video));

   const img = $('.thumb-img', card);
   const shape = artworkShape(video, inSeries);
   card.classList.add('shape-' + shape);
   img.dataset.src = artworkUrl(video, shape);
   observeThumbnail(card, img);

   if (video && video.category === 'unrecognized' &&
     (state.allowViewerIdentify || state.isAdmin)) {
    card.removeAttribute('role');
    const slot = document.createElement('div');
    slot.className = 'card-slot shape-' + shape;
    slot.setAttribute('role', 'listitem');
    const identifyBtn = document.createElement('button');
    identifyBtn.type = 'button';
    identifyBtn.className = 'card-identify-btn';
    identifyBtn.dataset.id = video.id;
    identifyBtn.textContent = 'Identify';
    identifyBtn.setAttribute('aria-label', 'Identify ' + (video.name || video.filename || 'file'));
    slot.appendChild(card);
    slot.appendChild(identifyBtn);
    return slot;
   }

   return card;
  }

  function buildSeriesCard(group) {
   const card = cardTemplate.content.firstElementChild.cloneNode(true);
   card.dataset.seriesId = group.id;
   card.classList.add('series-card');
   card.setAttribute('aria-label', 'Open ' + group.title);
   card.title = group.title;

   $('.card-title', card).textContent = group.title;
   $('.card-letter', card).textContent = (group.title || '?').charAt(0).toUpperCase();

   const count = group.episodes.length;
   const watchedCount = group.episodes.filter(ep => state.progress[ep.id] && state.progress[ep.id].finished).length;
   const sub = $('.card-subtitle', card);
   sub.textContent = watchedCount > 0
    ? watchedCount + ' / ' + count + ' watched'
    : count + (count === 1 ? ' episode' : ' episodes');
   sub.classList.remove('hidden');

   $('.card-size', card).textContent = humanSize(group.size);
   $('.card-date', card).textContent = group.newest ? formatDate(group.newest.modified) : '';

   const status = $('.card-status', card);
   if (status && count > 0 && watchedCount >= count) {
    status.textContent = '\u2713 Watched';
    status.classList.remove('hidden');
    status.classList.add('is-watched');
   }

   if (count > 0 && watchedCount > 0) {
    applyProgressBar(card, Math.min(1, watchedCount / count));
   }

   const poster = group.episodes.slice().sort(compareByEpisode)[0] || group.newest;
   const img = $('.thumb-img', card);
   if (poster) {
    // A series is represented by its poster, never by one episode's frame.
    const shape = poster.has_poster ? 'poster' : 'still';
    card.classList.add('shape-' + shape);
    img.dataset.src = artworkUrl(poster, shape);
    observeThumbnail(card, img);
   }

   return card;
  }

  function loadThumbnail(img) {
   if (!img.dataset.src || img.getAttribute('src')) return;
   attemptThumbnail(img, img.dataset.src);
  }

  function attemptThumbnail(img, src) {
   img.addEventListener('load', () => {
    img.classList.add('loaded');
    const letter = $('.card-letter', img.parentElement);
    if (letter) letter.classList.add('hidden');
   }, { once: true });
   img.addEventListener('error', () => retryThumbnail(img), { once: true });
   img.src = src;
  }

  function retryThumbnail(img) {
   img.removeAttribute('src');
   const attempt = Number(img.dataset.attempt || 0);
   if (attempt >= THUMB_RETRY_DELAYS.length) return;  // Keep the letter.
   img.dataset.attempt = String(attempt + 1);
   setTimeout(() => {
    if (!document.body.contains(img)) return;
    // Cache-bust so the browser does not reuse the 202 as the answer.
    attemptThumbnail(img, img.dataset.src + '&try=' + img.dataset.attempt);
   }, THUMB_RETRY_DELAYS[attempt]);
  }

  function setupThumbObserver() {
   if (!('IntersectionObserver' in window)) return;
   // Observe the card, not the <img>. The image is absolutely positioned
   // inside a padding-ratio box, and an engine that resolves its percentage
   // height to zero gives it no layout box, which the observer never reports.
   thumbObserver = new IntersectionObserver((entries, observer) => {
    entries.forEach(entry => {
     if (!entry.isIntersecting) return;
     observer.unobserve(entry.target);
     const img = $('.thumb-img', entry.target)
      || $('img[data-src]', entry.target);
     if (img) loadThumbnail(img);
    });
   }, { rootMargin: '300px 0px' });
  }

  // Safety net for engines where the observer never reports anything. Without
  // it, a TV browser that misbehaves here shows no thumbnails at all, forever.
  function ensureThumbnailsRequested() {
   clearTimeout(thumbFallbackTimer);
   thumbFallbackTimer = setTimeout(() => {
    const images = $$('.thumb-img', el.library);
    if (!images.length) return;
    if (images.some(img => img.getAttribute('src'))) return;
    images.forEach(loadThumbnail);
   }, 2500);
  }

  const GRID_CHUNK_SIZE = 60;
  const VIRTUAL_THRESHOLD = 300;
  const VIRTUAL_OVERSCAN_ROWS = 4;
  let renderedCount = 0;
  let gridSentinel = null;
  let gridObserver = null;
  let gridScrollBound = false;
  let gridResizeBound = false;
  let gridScrollRaf = 0;
  const vState = {
   active: false,
   startRow: -1,
   endRow: -1,
   cols: 1,
   rowGap: 20,
   cardHeight: 0,
   topSpacer: null,
   bottomSpacer: null,
   nodes: new Map()
  };

  function ensureGridSpacers() {
   if (!vState.topSpacer) {
    vState.topSpacer = document.createElement('div');
    vState.topSpacer.className = 'grid-spacer';
    vState.topSpacer.setAttribute('aria-hidden', 'true');
   }
   if (!vState.bottomSpacer) {
    vState.bottomSpacer = document.createElement('div');
    vState.bottomSpacer.className = 'grid-spacer';
    vState.bottomSpacer.setAttribute('aria-hidden', 'true');
   }
  }

  function resetVirtualState() {
   vState.active = false;
   vState.startRow = -1;
   vState.endRow = -1;
   vState.cardHeight = 0;
   vState.nodes.clear();
  }

  function measureVirtualMetrics() {
   const gridStyle = window.getComputedStyle ? window.getComputedStyle(el.grid) : null;
   let cols = 1;
   if (gridStyle && gridStyle.gridTemplateColumns && gridStyle.gridTemplateColumns !== 'none') {
    const tracks = gridStyle.gridTemplateColumns.trim().split(/\s+/).filter(Boolean);
    if (tracks.length > 0) cols = tracks.length;
   }
   const rowGap = gridStyle ? (parseFloat(gridStyle.rowGap) || 0) : 20;
   vState.cols = Math.max(1, cols);
   vState.rowGap = Math.max(0, rowGap);
   state.columns = vState.cols;
  }

  function updateVirtualWindow(forceRemeasure) {
   const entries = state.entries || [];
   if (!vState.active || !entries.length) return;
   if (!el.grid.isConnected || el.grid.classList.contains('hidden')) return;
   const rect = el.grid.getBoundingClientRect();
   if (rect.width <= 0) return;

   if (forceRemeasure || !vState.cardHeight) {
    measureVirtualMetrics();
   }
   const cols = vState.cols;
   const rowGap = vState.rowGap;
   const totalRows = Math.ceil(entries.length / cols);
   // Estimate initial card height from grid column width before first card is measured.
   const estCardW = Math.max(120, (rect.width - Math.max(0, cols - 1) * rowGap) / cols);
   const estCardH = vState.cardHeight > 0
    ? vState.cardHeight
    : (el.grid.classList.contains('grid-poster') ? estCardW * 1.5 + 64 : estCardW * 0.5625 + 68);
   const rowStride = estCardH + rowGap;

   const viewH = window.innerHeight || document.documentElement.clientHeight || 800;
   const scrollInGrid = Math.max(0, -rect.top);
   const startRow = Math.max(0, Math.floor(scrollInGrid / rowStride) - VIRTUAL_OVERSCAN_ROWS);
   const endRow = Math.min(totalRows, Math.ceil((scrollInGrid + viewH) / rowStride) + VIRTUAL_OVERSCAN_ROWS);

   if (!forceRemeasure && startRow === vState.startRow && endRow === vState.endRow) return;

   ensureGridSpacers();
   const startIdx = startRow * cols;
   const endIdx = Math.min(entries.length, endRow * cols);
   const keep = new Set();
   for (let i = startIdx; i < endIdx; i++) keep.add(i);

   // Preserve any currently loaded DOM node that remains in range so images don't flicker.
   vState.nodes.forEach((node, idx) => {
    if (!keep.has(idx)) {
     if (node.parentNode === el.grid) el.grid.removeChild(node);
     vState.nodes.delete(idx);
    }
   });

   if (vState.topSpacer.parentNode !== el.grid) el.grid.insertBefore(vState.topSpacer, el.grid.firstChild);
   let cursor = vState.topSpacer.nextSibling;
   for (let i = startIdx; i < endIdx; i++) {
    let node = vState.nodes.get(i);
    if (!node) {
     node = cardFor(entries[i]);
     node.dataset.vidx = String(i);
     vState.nodes.set(i, node);
    }
    if (node !== cursor) {
     el.grid.insertBefore(node, cursor);
    } else {
     cursor = cursor ? cursor.nextSibling : null;
    }
   }
   if (vState.bottomSpacer.parentNode !== el.grid) el.grid.appendChild(vState.bottomSpacer);
   else if (el.grid.lastChild !== vState.bottomSpacer) el.grid.appendChild(vState.bottomSpacer);

   if (vState.startRow === -1) {
    el.grid.classList.toggle('grid-poster',
     !state.seriesId && $$('.shape-poster', el.grid).length > $$('.shape-still', el.grid).length);
   }
   // Measure real card height after shape class settles for exact scrollbar geometry.
   const sample = vState.nodes.get(startIdx);
   if (sample) {
    const h = sample.getBoundingClientRect().height;
    if (h > 40) vState.cardHeight = h;
   }
   const finalStride = (vState.cardHeight > 0 ? vState.cardHeight : estCardH) + rowGap;
   const topH = startRow > 0 ? Math.max(0, Math.round(startRow * finalStride - rowGap)) : 0;
   const bottomH = endRow < totalRows ? Math.max(0, Math.round((totalRows - endRow) * finalStride - rowGap)) : 0;
   vState.topSpacer.style.height = topH + 'px';
   vState.topSpacer.hidden = topH <= 0;
   vState.bottomSpacer.style.height = bottomH + 'px';
   vState.bottomSpacer.hidden = bottomH <= 0;
   vState.startRow = startRow;
   vState.endRow = endRow;
   renderedCount = endIdx - startIdx;
   ensureThumbnailsRequested();
  }

  function checkGridScroll() {
   gridScrollRaf = 0;
   if (vState.active) {
    updateVirtualWindow(false);
    return;
   }
   if (!gridSentinel || !gridSentinel.parentNode || renderedCount >= (state.entries || []).length) return;
   const rect = gridSentinel.getBoundingClientRect();
   if (rect.top <= (window.innerHeight || document.documentElement.clientHeight || 800) + 600) {
    appendGridChunk();
   }
  }

  function ensureGridScrollListener() {
   if (!gridScrollBound) {
    gridScrollBound = true;
    window.addEventListener('scroll', () => {
     if (!gridScrollRaf) gridScrollRaf = requestAnimationFrame(checkGridScroll);
    }, { passive: true });
   }
   if (!gridResizeBound) {
    gridResizeBound = true;
    window.addEventListener('resize', () => {
     if (vState.active) updateVirtualWindow(true);
    }, { passive: true });
   }
  }

  function appendGridChunk() {
   if (vState.active) return false;
   const entries = state.entries || [];
   if (renderedCount >= entries.length) {
    if (gridSentinel && gridSentinel.parentNode) gridSentinel.parentNode.removeChild(gridSentinel);
    return false;
   }
   const end = Math.min(entries.length, renderedCount + GRID_CHUNK_SIZE);
   const fragment = document.createDocumentFragment();
   for (let i = renderedCount; i < end; i++) {
    fragment.appendChild(cardFor(entries[i]));
   }
   renderedCount = end;
   if (gridSentinel && gridSentinel.parentNode === el.grid) {
    el.grid.insertBefore(fragment, gridSentinel);
   } else {
    el.grid.appendChild(fragment);
   }
   if (renderedCount >= entries.length) {
    if (gridSentinel && gridSentinel.parentNode) gridSentinel.parentNode.removeChild(gridSentinel);
   } else {
    if (!gridSentinel) {
     gridSentinel = document.createElement('div');
     gridSentinel.className = 'grid-sentinel';
     gridSentinel.setAttribute('aria-hidden', 'true');
    }
    el.grid.appendChild(gridSentinel);
    ensureGridScrollListener();
    if (window.IntersectionObserver && !gridObserver) {
     gridObserver = new IntersectionObserver(items => {
      if (items.some(item => item.isIntersecting)) appendGridChunk();
     }, { rootMargin: '600px 0px' });
    }
    if (gridObserver) {
     gridObserver.disconnect();
     gridObserver.observe(gridSentinel);
    }
   }
   el.grid.classList.toggle('grid-poster',
    !state.seriesId && $$('.shape-poster', el.grid).length > $$('.shape-still', el.grid).length);
   requestAnimationFrame(measureColumns);
   ensureThumbnailsRequested();
   return true;
  }

  function renderGrid() {
   const entries = state.entries;
   const count = entries.length;
   const videoCount = state.filtered.length;
   const extCount = entries.filter(entry => entry.isExternal).length;
   el.mediaCount.textContent = videoCount + (videoCount === 1 ? ' video' : ' videos') +
    (extCount ? ' \u00b7 ' + extCount + ' external' : '');
   renderedCount = 0;
   resetVirtualState();
   if (gridObserver) gridObserver.disconnect();

   if (!count) {
    el.grid.replaceChildren();
    el.emptyTitle.textContent = state.videos.length ? 'No matches' : 'No videos found';
    el.emptyHint.textContent = state.videos.length
     ? 'Try a different search or filter.'
     : 'Add a media folder in Admin settings, then rescan.';
    const action = document.getElementById('empty-action');
    if (action) action.classList.toggle('hidden', state.videos.length > 0);
    el.emptyState.classList.remove('hidden');
    return;
   }

   el.emptyState.classList.add('hidden');
   el.grid.replaceChildren();
   if (count > VIRTUAL_THRESHOLD) {
    vState.active = true;
    ensureGridScrollListener();
    updateVirtualWindow(true);
    return;
   }
   appendGridChunk();
  }

  function renderContinueWatching() {
   // The server decides what belongs here: one row per series, and the next
   // episode once the last one was finished.
   const byId = new Map(state.videos.map(video => [video.id, video]));
   const items = state.continueWatching
    .map(entry => ({ video: byId.get(entry.id), entry: entry }))
    .filter(item => item.video);

   // Filtering or searching is a deliberate narrowing; a resume rail on top
   // of it is just noise. The hero already covers the first of these.
   if (!items.length || !isHomeView()) {
    el.continueSection.classList.add('hidden');
    el.continueRow.replaceChildren();
    return;
   }

   const fragment = document.createDocumentFragment();
   items.forEach(item => {
    const card = buildCard(item.video, false);
    card.classList.add('rail-card');
    // Always a landscape frame here: these are episodes in progress.
    const inner = $('.card', card) || card;
    card.classList.remove('shape-poster');
    card.classList.add('shape-still');
    inner.classList.remove('shape-poster');
    inner.classList.add('shape-still');
    const img = $('.thumb-img', card);
    img.dataset.src = artworkUrl(item.video, 'still');
    const code = episodeCode(item.video);
    const titleEl = $('.card-title', card);
    if (code) {
     titleEl.textContent = item.video.title || item.video.name || '';
    }
    if (item.video.series_id) {
     card.dataset.continueSeriesId = item.video.series_id;
     titleEl.classList.add('continue-series-link');
     titleEl.title = 'Open series';
    }
    const meta = $('.card-meta', card);
    const label = document.createElement('span');
    if (item.entry.next_up) {
     label.textContent = code ? code + ' \u00b7 Next episode' : 'Next episode';
    } else {
     const left = Math.max(0, item.entry.duration - item.entry.position);
     const timeText = item.entry.duration ? formatTime(left) + ' left' : 'Resume';
     label.textContent = code ? code + ' \u00b7 ' + timeText : timeText;
    }
    meta.replaceChildren(label);
    fragment.appendChild(card);
   });
   el.continueRow.replaceChildren(fragment);
   el.continueSection.classList.remove('hidden');
  }

    /* Rails hide their scrollbar, so a wheel has to move them.
     *
     * Measured: with the bar visible it ate 10px of every rail, and a wheel
     * over a rail scrolled the page anyway - dragging the bar was the only way
     * a mouse could reach the rest of the row. The page still scrolls once the
     * rail has nothing left to give, so a row never traps the wheel.
     */
  function onRailWheel(event) {
   const rail = event.target.closest && event.target.closest('.rail');
   if (!rail) return;
   const limit = rail.scrollWidth - rail.clientWidth;
   if (limit <= 0) return;

   // Lines rather than pixels on some mice; 16px is roughly one line.
   const step = event.deltaMode === 1 ? event.deltaY * 16 : event.deltaY;
   if (!step || Math.abs(step) <= Math.abs(event.deltaX)) return;
   if ((step < 0 && rail.scrollLeft <= 0) || (step > 0 && rail.scrollLeft >= limit)) return;

   rail.scrollLeft = Math.max(0, Math.min(limit, rail.scrollLeft + step));
   event.preventDefault();
  }

  function measureColumns() {
   const cards = $$('.card', el.grid);
   if (cards.length < 2) {
    state.columns = 1;
    return;
   }
   const firstTop = cards[0].offsetTop;
   let columns = 1;
   for (let i = 1; i < cards.length; i++) {
    if (cards[i].offsetTop === firstTop) columns++;
    else break;
   }
   state.columns = columns;
  }

  return {
   indexForSearch: indexForSearch,
   renderCategoryChips: renderCategoryChips,
   renderGenreFilter: renderGenreFilter,
   applyFilters: applyFilters,
   selectCategory: selectCategory,
   openSeries: openSeries,
   openMovie: openMovie,
   closeSeries: closeSeries,
   refreshMovieDetail: refreshMovieDetail,
   refreshSeriesDetail: refreshSeriesDetail,
   focusFirstCard: focusFirstCard,
   setupThumbObserver: setupThumbObserver,
   renderGrid: renderGrid,
   appendGridChunk: appendGridChunk,
   syncTopbar: syncTopbar,
   onRailWheel: onRailWheel,
   measureColumns: measureColumns,
   setExternal: setExternal
  };
 }

 window.LiteJelly = window.LiteJelly || {};
 window.LiteJelly.createLibraryView = createLibraryView;
 window.LiteJelly.episodeCode = episodeCode;
})();
