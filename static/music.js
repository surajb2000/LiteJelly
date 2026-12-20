/* LiteJelly Music library & persistent mini-player (no build step, DOM APIs only). */
(function () {
  'use strict';

  var state = {
    tracks: [],
    albums: [],
    artists: [],
    query: '',
    tab: 'albums',
    activeAlbumId: '',
    activeArtistName: '',
    queue: [],
    queueIndex: -1,
    shuffle: false,
    repeat: 'off', // off | all | one
    muted: false,
    hasMusicDirs: false
  };

  function $(id) { return document.getElementById(id); }

  function clear(node) {
    while (node && node.firstChild) { node.removeChild(node.firstChild); }
  }

  function formatTime(sec) {
    var total = Math.max(0, Math.floor(Number(sec) || 0));
    var h = Math.floor(total / 3600);
    var m = Math.floor((total % 3600) / 60);
    var s = total % 60;
    if (h > 0) {
      return h + ':' + (m < 10 ? '0' : '') + m + ':' + (s < 10 ? '0' : '') + s;
    }
    return m + ':' + (s < 10 ? '0' : '') + s;
  }

  function coverUrl(trackId, size) {
    return '/api/music/cover?id=' + encodeURIComponent(trackId) + '&w=' + (size || 320);
  }

  function streamUrl(trackId) {
    return '/media/music?id=' + encodeURIComponent(trackId);
  }

  function renderArt(container, trackId, fallbackText, isRound) {
    clear(container);
    container.classList.toggle('is-round', !!isRound);
    if (trackId) {
      var img = document.createElement('img');
      img.src = coverUrl(trackId, 360);
      img.alt = '';
      img.loading = 'lazy';
      img.onerror = function () {
        clear(container);
        container.appendChild(document.createTextNode((fallbackText || '?').charAt(0).toUpperCase()));
      };
      container.appendChild(img);
    } else {
      container.appendChild(document.createTextNode((fallbackText || '?').charAt(0).toUpperCase()));
    }
  }

  function matchesQuery(text) {
    if (!state.query) { return true; }
    return String(text || '').toLowerCase().indexOf(state.query) !== -1;
  }

  function applyTheme(prefs) {
    if (!prefs) { return; }
    if (prefs.theme) { document.documentElement.setAttribute('data-theme', prefs.theme); }
    if (prefs.accent) { document.documentElement.setAttribute('data-accent', prefs.accent); }
  }

  function setTab(tab) {
    state.tab = tab;
    state.activeAlbumId = '';
    state.activeArtistName = '';
    $('panel-album-detail').hidden = true;
    ['albums', 'artists', 'tracks'].forEach(function (name) {
      var active = name === tab;
      var btn = $('tab-' + name);
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      $('panel-' + name).hidden = !active;
    });
    renderCurrent();
  }

  function buildTrackRow(track, idx, listForQueue) {
    var current = state.queue[state.queueIndex];
    var row = document.createElement('button');
    row.type = 'button';
    row.className = 'track-row' + (current && current.id === track.id ? ' is-playing' : '');
    row.setAttribute('role', 'listitem');

    var num = document.createElement('span');
    num.className = 'track-num';
    num.appendChild(document.createTextNode(track.track_no > 0 ? String(track.track_no) : String(idx + 1)));

    var info = document.createElement('span');
    info.className = 'track-info';
    var name = document.createElement('span');
    name.className = 'track-name';
    name.appendChild(document.createTextNode(track.title));
    var meta = document.createElement('span');
    meta.className = 'track-meta';
    meta.appendChild(document.createTextNode(track.artist + ' \u00b7 ' + track.album));
    info.appendChild(name);
    info.appendChild(meta);

    var dur = document.createElement('span');
    dur.className = 'track-dur';
    dur.appendChild(document.createTextNode(track.duration > 0 ? formatTime(track.duration) : '—'));

    row.appendChild(num);
    row.appendChild(info);
    row.appendChild(dur);
    row.addEventListener('click', function () {
      startQueue(listForQueue, idx, false);
    });
    return row;
  }

  function renderAlbums() {
    var grid = $('albums-grid');
    clear(grid);
    var items = state.albums.filter(function (alb) {
      if (state.activeArtistName && alb.artist.toLowerCase() !== state.activeArtistName.toLowerCase()) {
        return false;
      }
      return matchesQuery(alb.title) || matchesQuery(alb.artist);
    });
    items.forEach(function (alb) {
      var card = document.createElement('button');
      card.type = 'button';
      card.className = 'music-card';
      card.setAttribute('role', 'listitem');
      var art = document.createElement('div');
      art.className = 'card-art';
      renderArt(art, alb.cover_track_id, alb.title, false);
      var title = document.createElement('div');
      title.className = 'card-title';
      title.appendChild(document.createTextNode(alb.title));
      var sub = document.createElement('div');
      sub.className = 'card-sub';
      sub.appendChild(document.createTextNode(alb.artist + (alb.year ? ' \u00b7 ' + alb.year : '')));
      card.appendChild(art);
      card.appendChild(title);
      card.appendChild(sub);
      card.addEventListener('click', function () { openAlbum(alb.id); });
      grid.appendChild(card);
    });
  }

  function renderArtists() {
    var grid = $('artists-grid');
    clear(grid);
    var items = state.artists.filter(function (art) { return matchesQuery(art.name); });
    items.forEach(function (artist) {
      var card = document.createElement('button');
      card.type = 'button';
      card.className = 'music-card';
      card.setAttribute('role', 'listitem');
      var art = document.createElement('div');
      art.className = 'card-art is-round';
      renderArt(art, artist.cover_track_id, artist.name, true);
      var title = document.createElement('div');
      title.className = 'card-title';
      title.appendChild(document.createTextNode(artist.name));
      var sub = document.createElement('div');
      sub.className = 'card-sub';
      sub.appendChild(document.createTextNode(
        artist.album_count + (artist.album_count === 1 ? ' album' : ' albums') +
        ' \u00b7 ' + artist.track_count + (artist.track_count === 1 ? ' track' : ' tracks')
      ));
      card.appendChild(art);
      card.appendChild(title);
      card.appendChild(sub);
      card.addEventListener('click', function () {
        setTab('albums');
        state.activeArtistName = artist.name;
        renderAlbums();
      });
      grid.appendChild(card);
    });
  }

  function renderTracks() {
    var list = $('tracks-list');
    clear(list);
    var items = state.tracks.filter(function (t) {
      return matchesQuery(t.title) || matchesQuery(t.artist) || matchesQuery(t.album);
    });
    items.forEach(function (t, i) { list.appendChild(buildTrackRow(t, i, items)); });
  }

  function openAlbum(albumId) {
    var album = null;
    for (var i = 0; i < state.albums.length; i++) {
      if (state.albums[i].id === albumId) { album = state.albums[i]; break; }
    }
    if (!album) { return; }
    state.activeAlbumId = albumId;
    var tracks = state.tracks.filter(function (t) { return t.album_id === albumId; });
    renderArt($('detail-cover'), album.cover_track_id, album.title, false);
    $('detail-title').textContent = album.title;
    $('detail-sub').textContent = album.artist + (album.year ? ' \u00b7 ' + album.year : '') +
      ' \u00b7 ' + tracks.length + (tracks.length === 1 ? ' track' : ' tracks');
    var list = $('detail-tracks');
    clear(list);
    tracks.forEach(function (t, idx) { list.appendChild(buildTrackRow(t, idx, tracks)); });
    $('album-play-all').onclick = function () { startQueue(tracks, 0, false); };
    $('album-shuffle').onclick = function () { startQueue(tracks, 0, true); };
    $('panel-albums').hidden = true;
    $('panel-artists').hidden = true;
    $('panel-tracks').hidden = true;
    $('panel-album-detail').hidden = false;
  }

  function renderCurrent() {
    if (state.activeAlbumId) {
      openAlbum(state.activeAlbumId);
      return;
    }
    if (state.tab === 'albums') { renderAlbums(); }
    else if (state.tab === 'artists') { renderArtists(); }
    else { renderTracks(); }
  }

  function renderQueue() {
    var list = $('queue-list');
    clear(list);
    state.queue.forEach(function (t, i) {
      var row = document.createElement('button');
      row.type = 'button';
      row.className = 'track-row' + (i === state.queueIndex ? ' is-playing' : '');
      row.setAttribute('role', 'listitem');
      var num = document.createElement('span');
      num.className = 'track-num';
      num.appendChild(document.createTextNode(String(i + 1)));
      var info = document.createElement('span');
      info.className = 'track-info';
      var name = document.createElement('span');
      name.className = 'track-name';
      name.appendChild(document.createTextNode(t.title));
      var meta = document.createElement('span');
      meta.className = 'track-meta';
      meta.appendChild(document.createTextNode(t.artist));
      info.appendChild(name);
      info.appendChild(meta);
      var dur = document.createElement('span');
      dur.className = 'track-dur';
      dur.appendChild(document.createTextNode(t.duration > 0 ? formatTime(t.duration) : '—'));
      row.appendChild(num);
      row.appendChild(info);
      row.appendChild(dur);
      row.addEventListener('click', function () { playAt(i); });
      list.appendChild(row);
    });
  }

  function shuffleArray(arr) {
    var copy = arr.slice();
    for (var i = copy.length - 1; i > 0; i--) {
      var j = Math.floor(Math.random() * (i + 1));
      var tmp = copy[i];
      copy[i] = copy[j];
      copy[j] = tmp;
    }
    return copy;
  }

  function startQueue(tracks, index, forceShuffle) {
    if (!tracks || !tracks.length) { return; }
    if (forceShuffle || state.shuffle) {
      state.shuffle = true;
      $('mp-shuffle').setAttribute('aria-pressed', 'true');
      if (forceShuffle) {
        state.queue = shuffleArray(tracks);
        playAt(0);
        return;
      }
      var chosen = tracks[index];
      var rest = tracks.filter(function (_, i) { return i !== index; });
      state.queue = [chosen].concat(shuffleArray(rest));
      playAt(0);
      return;
    }
    state.queue = tracks.slice();
    playAt(index);
  }

  function updateMediaSession(track) {
    if (!('mediaSession' in navigator) || typeof MediaMetadata !== 'function') { return; }
    var art = track.has_cover ? [{ src: coverUrl(track.id, 512), sizes: '512x512', type: 'image/webp' }] : [];
    navigator.mediaSession.metadata = new MediaMetadata({
      title: track.title,
      artist: track.artist,
      album: track.album,
      artwork: art
    });
  }

  function syncPlayButtons(playing) {
    $('mp-icon-play').hidden = playing;
    $('mp-icon-pause').hidden = !playing;
    $('mp-play').setAttribute('aria-label', playing ? 'Pause' : 'Play');
  }

  function playAt(index) {
    if (index < 0 || index >= state.queue.length) { return; }
    state.queueIndex = index;
    var track = state.queue[index];
    var audio = $('music-audio');
    $('mini-player').hidden = false;
    $('mp-title').textContent = track.title;
    $('mp-artist').textContent = track.artist + ' \u00b7 ' + track.album;
    renderArt($('mp-cover'), track.has_cover ? track.id : '', track.title, false);
    audio.src = streamUrl(track.id);
    audio.play().catch(function () {});
    updateMediaSession(track);
    renderQueue();
    renderCurrent();
  }

  function nextTrack(fromEnd) {
    if (!state.queue.length) { return; }
    if (fromEnd && state.repeat === 'one') {
      $('music-audio').currentTime = 0;
      $('music-audio').play().catch(function () {});
      return;
    }
    if (state.queueIndex + 1 < state.queue.length) {
      playAt(state.queueIndex + 1);
    } else if (state.repeat === 'all' || !fromEnd) {
      playAt(0);
    }
  }

  function prevTrack() {
    var audio = $('music-audio');
    if (audio.currentTime > 3) {
      audio.currentTime = 0;
      return;
    }
    if (!state.queue.length) { return; }
    var target = state.queueIndex > 0 ? state.queueIndex - 1 : state.queue.length - 1;
    playAt(target);
  }

  function wirePlayer() {
    var audio = $('music-audio');
    $('mp-play').addEventListener('click', function () {
      if (!audio.src) { return; }
      if (audio.paused) { audio.play().catch(function () {}); } else { audio.pause(); }
    });
    $('mp-next').addEventListener('click', function () { nextTrack(false); });
    $('mp-prev').addEventListener('click', prevTrack);
    $('mp-shuffle').addEventListener('click', function () {
      state.shuffle = !state.shuffle;
      this.setAttribute('aria-pressed', state.shuffle ? 'true' : 'false');
    });
    $('mp-repeat').addEventListener('click', function () {
      state.repeat = state.repeat === 'off' ? 'all' : (state.repeat === 'all' ? 'one' : 'off');
      this.classList.toggle('is-active', state.repeat !== 'off');
      $('mp-repeat-one').hidden = state.repeat !== 'one';
      this.setAttribute('aria-label', 'Repeat ' + state.repeat);
    });
    $('mp-mute').addEventListener('click', function () {
      state.muted = !state.muted;
      audio.muted = state.muted;
      this.setAttribute('aria-pressed', state.muted ? 'true' : 'false');
    });
    $('mp-volume').addEventListener('input', function () {
      audio.volume = Number(this.value);
      audio.muted = audio.volume === 0;
      state.muted = audio.muted;
      $('mp-mute').setAttribute('aria-pressed', state.muted ? 'true' : 'false');
    });
    $('mp-seek').addEventListener('input', function () {
      if (audio.duration > 0) {
        audio.currentTime = (Number(this.value) / 100) * audio.duration;
      }
    });
    $('mp-queue-btn').addEventListener('click', function () {
      var drawer = $('queue-drawer');
      drawer.hidden = !drawer.hidden;
      this.setAttribute('aria-expanded', drawer.hidden ? 'false' : 'true');
    });
    $('queue-close').addEventListener('click', function () {
      $('queue-drawer').hidden = true;
      $('mp-queue-btn').setAttribute('aria-expanded', 'false');
    });

    audio.addEventListener('play', function () { syncPlayButtons(true); });
    audio.addEventListener('pause', function () { syncPlayButtons(false); });
    audio.addEventListener('ended', function () { nextTrack(true); });
    audio.addEventListener('timeupdate', function () {
      $('mp-elapsed').textContent = formatTime(audio.currentTime);
      if (audio.duration > 0) {
        $('mp-duration').textContent = formatTime(audio.duration);
        $('mp-seek').value = String((audio.currentTime / audio.duration) * 100);
      }
    });

    if ('mediaSession' in navigator) {
      try {
        navigator.mediaSession.setActionHandler('play', function () { audio.play().catch(function () {}); });
        navigator.mediaSession.setActionHandler('pause', function () { audio.pause(); });
        navigator.mediaSession.setActionHandler('previoustrack', prevTrack);
        navigator.mediaSession.setActionHandler('nexttrack', function () { nextTrack(false); });
      } catch (e) { /* unsupported action */ }
    }
  }

  function loadLibrary() {
    fetch('/api/music/library', { credentials: 'same-origin' })
      .then(function (r) {
        if (r.status === 401) {
          $('music-gate').hidden = false;
          $('music-main').hidden = true;
          return null;
        }
        return r.json();
      })
      .then(function (data) {
        if (!data) { return; }
        state.tracks = data.tracks || [];
        state.albums = data.albums || [];
        state.artists = data.artists || [];
        state.hasMusicDirs = !!data.has_music_dirs;
        $('music-gate').hidden = true;
        $('music-main').hidden = false;
        $('music-counts').textContent =
          state.albums.length + (state.albums.length === 1 ? ' album' : ' albums') +
          ' \u00b7 ' + state.artists.length + (state.artists.length === 1 ? ' artist' : ' artists') +
          ' \u00b7 ' + state.tracks.length + (state.tracks.length === 1 ? ' track' : ' tracks');
        $('music-empty').hidden = state.tracks.length > 0;
        renderCurrent();
      })
      .catch(function () {
        $('music-counts').textContent = 'Could not load music library.';
      });
  }

  function loadSession() {
    fetch('/api/auth/session', { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data && data.user) {
          var name = data.user.display_name || data.user.username || '';
          $('music-who-name').textContent = name;
          $('music-who-avatar').textContent = (name || '?').charAt(0).toUpperCase();
          $('music-who').hidden = false;
        }
        if (data && data.is_admin) { $('music-admin-link').hidden = false; }
      })
      .catch(function () {});
    fetch('/api/auth/preferences', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) { if (data && data.preferences) { applyTheme(data.preferences); } })
      .catch(function () {});
  }

  document.addEventListener('DOMContentLoaded', function () {
    $('tab-albums').addEventListener('click', function () { setTab('albums'); });
    $('tab-artists').addEventListener('click', function () { setTab('artists'); });
    $('tab-tracks').addEventListener('click', function () { setTab('tracks'); });
    $('album-back').addEventListener('click', function () {
      state.activeAlbumId = '';
      $('panel-album-detail').hidden = true;
      setTab(state.tab);
    });
    $('music-search-input').addEventListener('input', function () {
      state.query = this.value.trim().toLowerCase();
      renderCurrent();
    });
    $('music-search-form').addEventListener('submit', function (e) { e.preventDefault(); });
    wirePlayer();
    loadSession();
    loadLibrary();
  });
})();
