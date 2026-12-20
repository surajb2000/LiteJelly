/* Viewer "Identify" dialog for unrecognized items. app.js loads this file the
 * first time someone opens the dialog, keeping it out of the TV startup bundle.
 */
(function () {
  'use strict';

  function createIdentify(deps) {
   const { state, el, $, $$, API, getJSON, postJSON, showToast, loadLibrary,
    glidePill, trapFocus, isTypingTarget, focusFirstCard } = deps;

 function identifyModalOpen() {
   return el.identifyModal && !el.identifyModal.classList.contains('hidden');
  }

 function suggestIdentifyQuery(video, scope) {
   if (!video) return '';
   if (scope === 'folder' && video.folder) {
   const parts = String(video.folder).split('/');
   const leaf = parts[parts.length - 1] || '';
   if (leaf) return leaf;
  }
   return video.name || video.title || '';
  }

 function setIdentifyKind(kind) {
   if (!state.identifyTarget) return;
   state.identifyTarget.kind = kind;
   let activeBtn = null;
   $$('button', el.identifyKindGroup).forEach(btn => {
   const active = btn.dataset.kind === kind;
   btn.classList.toggle('active', active);
   btn.setAttribute('aria-checked', active ? 'true' : 'false');
   if (active) activeBtn = btn;
   });
   glidePill(el.identifyKindGroup, activeBtn);
  }

 function setIdentifyScope(scope) {
   if (!state.identifyTarget) return;
   state.identifyTarget.scope = scope;
   let activeBtn = null;
   $$('button', el.identifyScopeGroup).forEach(btn => {
   const active = btn.dataset.scope === scope;
   btn.classList.toggle('active', active);
   btn.setAttribute('aria-checked', active ? 'true' : 'false');
   if (active) activeBtn = btn;
   });
   glidePill(el.identifyScopeGroup, activeBtn);
  }

 function openIdentifyModal(videoId, triggerEl) {
   let video = null;
   for (let i = 0; i < state.videos.length; i++) {
   if (state.videos[i].id === videoId) {
    video = state.videos[i];
    break;
   }
  }
   if (!video) return;
   if (!state.allowViewerIdentify && !state.isAdmin) return;
   const isSuggestion = video.category !== 'unrecognized' && !state.isAdmin;

   const hasFolder = !!(video.folder && String(video.folder).trim());
   const defaultScope = hasFolder ? 'folder' : 'file';
   const defaultKind = (video.category === 'movies' || video.category === 'shows' || video.category === 'anime')
    ? video.category
    : ((video.season !== null && video.season !== undefined) ? 'shows' : 'movies');
   const initialTitle = suggestIdentifyQuery(video, defaultScope);

   state.identifyReturnFocus = triggerEl || document.activeElement;
   state.identifyBusy = false;
   state.identifyTarget = {
   video: video,
   kind: defaultKind,
   scope: defaultScope,
   posterUrl: '',
   backdropUrl: '',
   matchedTitle: '',
   isSuggestion: isSuggestion
   };

   el.identifySub.textContent = video.folder
   ? (video.folder + ' / ' + video.filename)
   : (video.filename || video.name || '');
   el.identifyScopeRow.classList.toggle('hidden', !hasFolder);
   setIdentifyKind(defaultKind);
   setIdentifyScope(defaultScope);
   el.identifyQuery.value = initialTitle;
   el.identifyTitle.value = initialTitle;
   el.identifyYear.value = video.year ? String(video.year) : '';
   el.identifySearchStatus.textContent = isSuggestion
    ? 'Already recognized — edits are sent to Admin for approval before updating .nfo files.'
    : '';
   el.identifyResults.replaceChildren();
   el.identifySave.textContent = isSuggestion ? 'Submit suggestion' : 'Save match';
   el.identifySave.disabled = false;
   el.identifySearchBtn.disabled = false;

   el.identifyModal.classList.remove('hidden');
   glidePill(el.identifyKindGroup, $('.chip.active', el.identifyKindGroup), true);
   if (hasFolder) glidePill(el.identifyScopeGroup, $('.chip.active', el.identifyScopeGroup), true);
   el.identifyQuery.focus();
   el.identifyQuery.select();
  }

 function closeIdentifyModal() {
   if (!identifyModalOpen()) return;
   el.identifyModal.classList.add('hidden');
   const back = state.identifyReturnFocus;
   state.identifyTarget = null;
   state.identifyReturnFocus = null;
   state.identifyBusy = false;
   if (back && document.contains(back) && back.offsetParent !== null) {
   back.focus();
   } else {
   focusFirstCard();
  }
  }

 function handleIdentifyModalKeys(event) {
   const isBack = event.key === 'Escape' || event.key === 'BrowserBack' ||
         event.keyCode === 10009 || event.keyCode === 461 ||
         (event.key === 'Backspace' && !isTypingTarget(document.activeElement));
   if (isBack) {
   event.preventDefault();
   closeIdentifyModal();
   return;
  }
   if (trapFocus(el.identifyModal, event)) return;
  }

 function renderIdentifyResults(results) {
   el.identifyResults.replaceChildren();
   results.forEach(item => {
   const btn = document.createElement('button');
   btn.type = 'button';
   btn.className = 'identify-result';
   btn.setAttribute('role', 'listitem');

   const thumb = document.createElement('span');
   thumb.className = 'identify-result-thumb';
   const fallbackLetter = () => {
    const letter = document.createElement('span');
    letter.className = 'identify-result-letter';
    letter.textContent = (item.title || '?').charAt(0).toUpperCase();
    thumb.replaceChildren(letter);
   };
   if (item.preview_url) {
    const img = document.createElement('img');
    img.src = item.preview_url;
    img.alt = '';
    img.decoding = 'async';
    img.addEventListener('error', fallbackLetter);
    thumb.appendChild(img);
   } else {
    fallbackLetter();
   }

   const body = document.createElement('span');
   body.className = 'identify-result-body';

   const head = document.createElement('span');
   head.className = 'identify-result-title';
   head.textContent = item.title + (item.year ? (' (' + item.year + ')') : '');

   const sourceName = item.provider || item.source || '';
   const source = document.createElement('span');
   source.className = 'identify-result-source';
   source.textContent = sourceName;
   if (sourceName) head.appendChild(source);

   const overview = document.createElement('span');
   overview.className = 'identify-result-overview';
   overview.textContent = item.overview || 'No description available.';

   body.appendChild(head);
   body.appendChild(overview);
   btn.appendChild(thumb);
   btn.appendChild(body);

   btn.addEventListener('click', () => {
    $$('.identify-result', el.identifyResults).forEach(row => {
     row.classList.remove('is-selected');
     row.removeAttribute('aria-current');
    });
    btn.classList.add('is-selected');
    btn.setAttribute('aria-current', 'true');
    el.identifyTitle.value = item.title || '';
    el.identifyYear.value = item.year ? String(item.year) : '';
    if (state.identifyTarget) {
     state.identifyTarget.matchedTitle = item.title || '';
     state.identifyTarget.posterUrl = item.poster_url || '';
     state.identifyTarget.backdropUrl = item.backdrop_url || '';
    }
   });

   el.identifyResults.appendChild(btn);
   });
  }

 async function searchIdentifyOnline(event) {
   if (event) event.preventDefault();
   if (!state.identifyTarget || state.identifyBusy) return;
   const q = el.identifyQuery.value.trim();
   if (!q) {
   el.identifySearchStatus.textContent = 'Enter a title to search.';
   el.identifyQuery.focus();
   return;
  }
   state.identifyBusy = true;
   el.identifySearchBtn.disabled = true;
   el.identifySearchStatus.textContent = 'Searching...';
   el.identifyResults.replaceChildren();
   try {
   const url = API.librarySearch +
    '?q=' + encodeURIComponent(q) +
    '&kind=' + encodeURIComponent(state.identifyTarget.kind) +
    '&video_id=' + encodeURIComponent(state.identifyTarget.video.id);
   const data = await getJSON(url);
   if (!identifyModalOpen() || !state.identifyTarget) return;
   const results = Array.isArray(data.results) ? data.results : [];
   if (results.length) {
    el.identifySearchStatus.textContent = 'Pick a match below or edit the title directly.';
    renderIdentifyResults(results);
   } else {
    el.identifySearchStatus.textContent =
     data.message || 'No matches found online. Enter a title below to save manually.';
   }
   } catch (err) {
   if (identifyModalOpen()) {
    el.identifySearchStatus.textContent = err.message || 'Online search failed.';
   }
   } finally {
   state.identifyBusy = false;
   el.identifySearchBtn.disabled = false;
  }
  }

 async function saveIdentifyMatch() {
   if (!state.identifyTarget || state.identifyBusy) return;
   const target = state.identifyTarget;
   const title = el.identifyTitle.value.trim();
   if (!title) {
   el.identifySearchStatus.textContent = 'Enter a title before saving.';
   el.identifyTitle.focus();
   return;
  }
   const yearRaw = el.identifyYear.value.trim();
   let yearVal = null;
   if (yearRaw) {
   const parsedYear = parseInt(yearRaw, 10);
   if (isNaN(parsedYear) || parsedYear < 1800 || parsedYear > 2200) {
    el.identifySearchStatus.textContent = 'Year must be between 1800 and 2200.';
    el.identifyYear.focus();
    return;
   }
   yearVal = parsedYear;
  }
   const sameMatchedTitle = target.matchedTitle && title === target.matchedTitle;
   const payload = {
   video_id: target.video.id,
   scope: target.scope,
   kind: target.kind,
   title: title,
   year: yearVal,
   poster_url: sameMatchedTitle ? (target.posterUrl || '') : '',
   backdrop_url: sameMatchedTitle ? (target.backdropUrl || '') : ''
   };
   state.identifyBusy = true;
   el.identifySave.disabled = true;
   el.identifySearchStatus.textContent = 'Saving match and updating library...';
   try {
   const response = await postJSON(API.libraryIdentify, payload);
   let body = {};
   try {
    body = await response.json();
   } catch (err) {
    body = {};
   }
   if (!response.ok) {
    throw new Error((body && body.error) || 'Could not save match');
   }
   closeIdentifyModal();
   if (body && body.queued) {
    showToast(body.message || 'Edit submitted for admin approval');
    return;
   }
   showToast('Identified: ' + title);
   await loadLibrary({ silent: true });
   } catch (err) {
   el.identifySearchStatus.textContent = err.message || 'Could not save match.';
   } finally {
   state.identifyBusy = false;
   el.identifySave.disabled = false;
  }
  }

   el.identifyClose.addEventListener('click', closeIdentifyModal);
   el.identifyCancel.addEventListener('click', closeIdentifyModal);
   el.identifyModal.addEventListener('click', event => {
   if (event.target === el.identifyModal) closeIdentifyModal();
   });
   el.identifyKindGroup.addEventListener('click', event => {
   const btn = event.target.closest('button[data-kind]');
   if (btn) setIdentifyKind(btn.dataset.kind);
   });
   el.identifyScopeGroup.addEventListener('click', event => {
   const btn = event.target.closest('button[data-scope]');
   if (btn) setIdentifyScope(btn.dataset.scope);
   });
   el.identifySearchForm.addEventListener('submit', searchIdentifyOnline);
   el.identifySave.addEventListener('click', saveIdentifyMatch);

   return { open: openIdentifyModal, isOpen: identifyModalOpen, handleKeys: handleIdentifyModalKeys };
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.createIdentify = createIdentify;
})();
