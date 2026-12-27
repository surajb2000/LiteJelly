# Run subtitle mutations in an isolated copy; any unproven mutation fails the command.
$ErrorActionPreference = 'Stop'

$mutations = @(
    @{ file = 'static/subtitles.js';     name = 'offset back in the URL';     from = "'&track=' + encodeURIComponent(track.id) +`n        (attempt ? '&retry=' + attempt : '');"; to = "'&track=' + encodeURIComponent(track.id) + '&offset=0.00' +`n        (attempt ? '&retry=' + attempt : '');" }
    @{ file = 'static/subtitles.js';     name = 'lookup by currentTime';      from = '? mediaTime : deps.displayTime();';                     to = '? mediaTime : el.video.currentTime;' }
    @{ file = 'static/subtitles.js';     name = 'rebuild on every restart';   from = 'if (state.subtitleSignature === subtitleSignature(plan)) {'; to = 'if (false) {' }
    @{ file = 'static/subtitles.js';     name = 'clear cues on every restart'; from = 'if (state.subtitleSignature && state.subtitleSignature !== subtitleSignature(plan)) {'; to = 'if (true) {' }
    @{ file = 'static/app.js';           name = 'deselect on restart';        from = "   state.appliedAudioOffset = state.audioOffset;`n   state.lastSavedPosition = -1;"; to = "   state.activeSubtitle = 'off';`n   state.appliedAudioOffset = state.audioOffset;`n   state.lastSavedPosition = -1;" }
    @{ file = 'static/subtitles.js';     name = 'no retry on failure';        from = 'addSubtitleTrack(plan, track, attempt + 1);';           to = 'void 0;' }
    @{ file = 'static/subtitles.js';     name = 'silent give-up';             from = "deps.showToast('Could not load ' + track.label + ' subtitles', 4000);"; to = 'void 0;' }
    @{ file = 'static/subtitles.js';     name = 'reuse the dead element';     from = "        if (attempt >= SUBTITLE_RETRIES.length) {`n          finishOperation(operation, track.id);`n          trackErrors[track.id]"; to = "        if (attempt >= SUBTITLE_RETRIES.length) {`n          void 0;`n          trackErrors[track.id]" }
    @{ file = 'static/subtitles.js';     name = 'retry duplicates the track'; from = "          if (trackStore[track.id]) return;`n          addSubtitleTrack(plan, track, attempt + 1);"; to = "          if (false) return;`n          addSubtitleTrack(plan, track, attempt + 1);" }
    @{ file = 'litejelly/subtitles.py';  name = 'cache writer translates'; platform = 'win32'; from = 'with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:'; to = 'with os.fdopen(fd, "w", encoding="utf-8") as handle:' }
    @{ file = 'litejelly/subtitles.py';  name = 'vtt endings left alone';   from = "    text = text.replace(`"\r\n`", `"\n`").replace(`"\r`", `"\n`").lstrip(`"\ufeff`")`n    if not text.lstrip()"; to = "    text = text.lstrip(`"\ufeff`")`n    if not text.lstrip()" }
    @{ file = 'litejelly/subtitles.py';  name = 'old conversions reused';   from = 'key = f"v{CACHE_VERSION}|{video_path}|{stat.st_mtime_ns}|{track_id}"'; to = 'key = f"{video_path}|{stat.st_mtime_ns}|{track_id}"' }
    @{ file = 'static/subtitles.js';     name = 'cue pinned to the screen';   from = "el.subtitleLayer.style.setProperty('--subtitle-rest', Math.round(rest) + 'px');"; to = 'void 0;' }
    @{ file = 'static/subtitles.js';     name = 'fill treated as letterbox';  from = "if (state.aspect === 'contain' && video.videoWidth"; to = 'if (video.videoWidth' }
    @{ file = 'static/subtitles.js';     name = 'raised under the dock';      from = 'const raised = Math.max(box.height * 0.2, rest);'; to = 'const raised = rest;' }
    @{ file = 'static/app.js';           name = 'not redone on a new file'; from = "     }`n   placeSubtitleLayer();`n   });"; to = "     }`n   });" }
    @{ file = 'static/app.js';           name = 'not redone on resize';       from = 'else placeSubtitleLayer();'; to = 'else void 0;' }
)
$mutations | ConvertTo-Json -Depth 5 -Compress | python "$PSScriptRoot/mutation_runner.py" --suite tests.test_subtitles
exit $LASTEXITCODE
