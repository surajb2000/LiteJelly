/* On-demand extension stream controls (server, audio version, HLS/source quality, preferences). */
(function () {
  'use strict';

  const LANG_KEY = 'litejelly_ext_audio_lang';

  function createExtControls(deps) {
    const state = deps.state;
    const el = deps.el;
    const menu = window.LiteJelly;
    // Separate HLS audio renditions (EXT-X-MEDIA TYPE=AUDIO), e.g. several dubs.
    let hlsInst = null;
    let audioTracks = [];

    function storedLang() {
      try { return localStorage.getItem(LANG_KEY) || ''; } catch (err) { return ''; }
    }

    function trackLabel(track, index) {
      return track.name || track.lang || ('Track ' + (index + 1));
    }

    function prefs() {
      return state.extPreferences || { server_id: '', audio_type: '', quality: '' };
    }

    function savePref(patch) {
      const plan = state.playback;
      if (!plan || !plan.ext_id) return;
      const next = Object.assign({
        server_id: prefs().server_id || '',
        audio_type: prefs().audio_type || '',
        quality: prefs().quality || ''
      }, patch || {});
      state.extPreferences = next;
      deps.postJSON(deps.apiUrl, deps.viewerPayload({
        ext_id: plan.ext_id,
        server_id: next.server_id,
        audio_type: next.audio_type,
        quality: next.quality
      })).catch(() => {});
    }

    function syncServerButton() {
      if (!el.btnServer) return;
      const show = state.servers.length >= 1 || state.audioVersions.length >= 2 || audioTracks.length >= 2;
      el.btnServer.classList.toggle('hidden', !show);
      if (!show) return;
      const audioEntry = state.audioVersions.find(v => v.id === state.audioType);
      const lbl = state.serverLabel || 'Server';
      el.serverLabel.textContent = deps.trimLabel(audioEntry ? lbl + ' · ' + audioEntry.label : lbl, 14);
      el.btnServer.title = 'Server: ' + lbl + (audioEntry ? ' (' + audioEntry.label + ')' : '');
    }

    function renderServerMenu() {
      const target = el.serverMenu;
      if (!target) return;
      target.replaceChildren();
      target.appendChild(menu.popupHeading('Server'));
      const saved = prefs();

      state.servers.forEach(srv => {
        const item = menu.popupItem({
          role: 'menuitemradio',
          checked: state.server === srv.id,
          label: srv.label,
          detail: saved.server_id === srv.id ? 'Preferred' : ''
        });
        item.dataset.serverId = srv.id;
        target.appendChild(item);
      });

      if (state.audioVersions.length >= 2) {
        target.appendChild(menu.popupHeading('Audio version'));
        state.audioVersions.forEach(ver => {
          const item = menu.popupItem({
            role: 'menuitemradio',
            checked: state.audioType === ver.id,
            label: ver.label,
            detail: saved.audio_type === ver.id ? 'Preferred' : ''
          });
          item.dataset.audioVersion = ver.id;
          target.appendChild(item);
        });
      }

      if (audioTracks.length >= 2 && hlsInst) {
        target.appendChild(menu.popupHeading('Audio language'));
        const saved = storedLang();
        audioTracks.forEach((track, index) => {
          const item = menu.popupItem({
            role: 'menuitemradio',
            checked: hlsInst.audioTrack === index,
            label: trackLabel(track, index),
            detail: track.lang && track.lang === saved ? 'Preferred' : (track.default ? 'Default' : '')
          });
          item.dataset.audioLang = String(index);
          target.appendChild(item);
        });
      }

      if (state.extFallbackNote) {
        const note = document.createElement('div');
        note.className = 'popup-note';
        note.textContent = state.extFallbackNote;
        target.appendChild(note);
      }

      if (saved.server_id || saved.audio_type || saved.quality) {
        const reset = document.createElement('button');
        reset.type = 'button';
        reset.className = 'popup-reset';
        reset.dataset.role = 'reset-ext-pref';
        reset.textContent = 'Reset saved preferences';
        target.appendChild(reset);
      }
    }

    async function selectServer(serverId) {
      deps.closeServerMenu();
      if (!serverId || serverId === state.server) return;
      const entry = state.servers.find(s => s.id === serverId);
      savePref({ server_id: serverId });
      try {
        const next = await deps.restartStream({ server: serverId, audio_type: state.audioType, quality: '' });
        if (next) deps.showToast('Server: ' + (entry ? entry.label : serverId), 2500);
      } catch (err) {
        deps.showToast('Could not switch server: ' + err.message, 4000);
      }
    }

    async function selectAudioVersion(audioType) {
      deps.closeServerMenu();
      if (!audioType || audioType === state.audioType) return;
      const entry = state.audioVersions.find(v => v.id === audioType);
      savePref({ audio_type: audioType });
      try {
        const next = await deps.restartStream({ server: state.server, audio_type: audioType, quality: '' });
        if (next) deps.showToast('Version: ' + (entry ? entry.label : audioType), 2500);
      } catch (err) {
        deps.showToast('Could not switch version: ' + err.message, 4000);
      }
    }

    function resetPreferences() {
      deps.closeServerMenu();
      savePref({ server_id: '', audio_type: '', quality: '' });
      state.extFallbackNote = '';
      deps.showToast('Cleared saved extension preferences', 2500);
    }

    function selectAudioLanguage(index) {
      deps.closeServerMenu();
      const track = audioTracks[index];
      if (!hlsInst || !track) return;
      // hls.js swaps renditions in place, so playback keeps its position.
      hlsInst.audioTrack = index;
      try { localStorage.setItem(LANG_KEY, track.lang || ''); } catch (err) { /* storage unavailable */ }
      deps.showToast('Audio: ' + trackLabel(track, index), 2500);
    }

    function readAudioTracks(inst) {
      if (inst !== hlsInst) return;
      audioTracks = Array.isArray(inst.audioTracks) ? inst.audioTracks : [];
      const wantLang = storedLang();
      if (wantLang && audioTracks.length >= 2 && !inst.__ljLangApplied) {
        inst.__ljLangApplied = true;
        const idx = audioTracks.findIndex(t => t.lang === wantLang);
        if (idx >= 0 && idx !== inst.audioTrack) inst.audioTrack = idx;
      }
      syncServerButton();
    }

    function onHlsLevels(levels, inst) {
      hlsInst = inst || null;
      audioTracks = [];
      if (inst) {
        // hls.js fills audioTracks just after MANIFEST_PARSED, so follow its update event.
        if (window.Hls && window.Hls.Events) {
          inst.on(window.Hls.Events.AUDIO_TRACKS_UPDATED, () => readAudioTracks(inst));
        }
        readAudioTracks(inst);
      }
      const list = Array.isArray(levels) ? levels : [];
      const byHeight = {};
      const unique = [];
      list.forEach(lv => {
        if (lv.height > 0) {
          const prev = byHeight[lv.height];
          if (!prev || (lv.bitrate || 0) > (prev.bitrate || 0)) byHeight[lv.height] = lv;
        } else {
          unique.push(lv);
        }
      });
      Object.keys(byHeight).map(Number).sort((a, b) => b - a).forEach(h => unique.push(byHeight[h]));
      state.hlsLevels = unique;
      state.hlsLevelIndex = -1;

      const prefQ = prefs().quality;
      if (prefQ && unique.length > 1) {
        const want = String(prefQ).trim().toLowerCase();
        const match = unique.find(lv => lv.label.toLowerCase() === want || (lv.height > 0 && String(lv.height) === want));
        const t = deps.getTransport();
        if (match && t && t.setHlsLevel(match.index)) {
          state.hlsLevelIndex = match.index;
          state.extQuality = match.label;
        } else {
          deps.showToast(prefQ + ' unavailable, using Auto', 3000);
        }
      }
      deps.updateQualityLabel();
      deps.renderQualityMenu();
    }

    function renderQualityMenu() {
      const target = el.qualityMenu;
      target.replaceChildren();
      target.appendChild(menu.popupHeading('Quality'));

      if (state.hlsLevels.length > 1) {
        const autoItem = menu.popupItem({
          role: 'menuitemradio',
          checked: state.hlsLevelIndex < 0,
          label: 'Auto',
          detail: 'Adaptive HLS'
        });
        autoItem.dataset.hlsLevel = '-1';
        autoItem.dataset.qualityId = 'Auto';
        target.appendChild(autoItem);

        state.hlsLevels.forEach(lv => {
          const item = menu.popupItem({
            role: 'menuitemradio',
            checked: state.hlsLevelIndex === lv.index,
            label: lv.label,
            detail: lv.bitrate > 0 ? Math.round(lv.bitrate / 1000) + ' kbps' : 'HLS variant'
          });
          item.dataset.hlsLevel = String(lv.index);
          item.dataset.qualityId = lv.label;
          target.appendChild(item);
        });
        return;
      }

      const qList = state.qualities.length ? state.qualities : [{ id: 'Auto', label: 'Auto', height: 0 }];
      qList.forEach(level => {
        const item = menu.popupItem({
          role: 'menuitemradio',
          checked: (state.extQuality || 'Auto').toLowerCase() === String(level.id || '').toLowerCase(),
          label: level.label,
          detail: qList.length === 1 ? 'Adaptive / source default' : (level.height ? level.height + 'p stream' : 'Source variant')
        });
        item.dataset.qualityId = level.id;
        target.appendChild(item);
      });
    }

    async function selectQuality(qualityId, hlsLevelAttr) {
      deps.closeQualityMenu();
      const t = deps.getTransport();
      if (hlsLevelAttr !== undefined && state.hlsLevels.length > 1) {
        const idx = parseInt(hlsLevelAttr, 10);
        if (!isNaN(idx) && t && t.setHlsLevel(idx)) {
          state.hlsLevelIndex = idx;
          state.extQuality = idx < 0 ? 'Auto' : qualityId;
          savePref({ quality: idx < 0 ? '' : qualityId });
          deps.updateQualityLabel();
          deps.showToast('Quality: ' + state.extQuality, 2500);
          return;
        }
      }
      if (!qualityId || qualityId.toLowerCase() === (state.extQuality || 'Auto').toLowerCase()) return;
      savePref({ quality: qualityId.toLowerCase() === 'auto' ? '' : qualityId });
      try {
        const next = await deps.restartStream({ server: state.server, audio_type: state.audioType, quality: qualityId });
        if (next) deps.showToast('Quality: ' + (next.quality || qualityId), 2500);
      } catch (err) {
        deps.showToast('Could not switch quality: ' + err.message, 4000);
      }
    }

    function syncPlan(plan) {
      state.hlsLevels = [];
      state.hlsLevelIndex = -1;
      state.server = plan.server || '';
      state.serverLabel = plan.server_label || 'Server';
      state.servers = Array.isArray(plan.servers) ? plan.servers : [];
      state.audioType = plan.audio_type || '';
      state.audioVersions = Array.isArray(plan.audio_versions) ? plan.audio_versions : [];
      state.extQuality = plan.quality || 'Auto';
      state.extPreferences = plan.ext_preferences || { server_id: '', audio_type: '', quality: '' };
      state.extFallbackNote = plan.fallback_note || '';
      hlsInst = null;
      audioTracks = [];
      syncServerButton();
    }

    function handleServerClick(event) {
      const item = event.target.closest('.popup-item, .popup-reset');
      if (!item) return;
      if (item.dataset.role === 'reset-ext-pref') resetPreferences();
      else if (item.dataset.audioLang) selectAudioLanguage(Number(item.dataset.audioLang));
      else if (item.dataset.audioVersion) selectAudioVersion(item.dataset.audioVersion);
      else if (item.dataset.serverId) selectServer(item.dataset.serverId);
    }

    return {
      syncPlan: syncPlan,
      syncServerButton: syncServerButton,
      renderServerMenu: renderServerMenu,
      handleServerClick: handleServerClick,
      selectServer: selectServer,
      selectAudioVersion: selectAudioVersion,
      resetPreferences: resetPreferences,
      onHlsLevels: onHlsLevels,
      renderQualityMenu: renderQualityMenu,
      selectQuality: selectQuality
    };
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.createExtControls = createExtControls;
})();
