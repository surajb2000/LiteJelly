"""Keeping subtitles on screen for the whole film.

Cue timings used to be re-based by the server for whatever time the pipe had
been restarted at, so the entire subtitle file was fetched again on every
single seek. Measured in a browser: eight seeks cost eight fetches.

That made a fragile thing frequent. A track whose fetch fails ends up in
readyState ERROR with zero cues, and nothing retried it, so subtitles were
gone for the rest of the film. Toggling them off and on could not bring them
back either - measured: after one aborted fetch, toggling left the track at
readyState 3 with cues 0 and nothing painted.

displayTime() is already absolute on every transport, so the cues are now
fetched once in the file's own timeline and looked up against that. Eight
seeks now cost one fetch, and a failed fetch is retried.

Run with:  python -m unittest discover -s tests
"""

import re
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from litejelly import subtitles

STATIC = Path(__file__).resolve().parent.parent / "static"


def read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def body(text: str, start: str, end: str) -> str:
    head = text.index(start)
    return text[head:text.index(end, head + len(start))]


class ExistingFileTests(unittest.TestCase):
    """Subtitles that were already on disk, not ones added through the player.

    A file downloaded from anywhere is usually CRLF. Converting it kept those
    endings, and writing the conversion on Windows turned each \\r\\n into
    \\r\\r\\n, which came back out of the cache as a blank line between a
    timing and its text - and a blank line is what ends a cue. Measured: the
    first serve was fine and every serve after it had cues with timings and no
    words at all.
    """

    SRT = ("1\r\n00:00:01,000 --> 00:00:03,000\r\nFirst line.\r\n\r\n"
           "2\r\n00:00:04,000 --> 00:00:06,000\r\nSecond line.\r\n")
    VTT = ("WEBVTT\r\n\r\n00:00:01.000 --> 00:00:03.000\r\nFirst line.\r\n\r\n"
           "00:00:04.000 --> 00:00:06.000\r\nSecond line.\r\n")

    def setUp(self):
        self.dir = TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.video = self.root / "Probe (2024).mkv"
        self.video.write_bytes(b"x" * 4096)
        self.service = subtitles.SubtitleService(None, self.root / "cache")

    def tearDown(self):
        self.dir.cleanup()

    def _serve_twice(self, suffix, payload):
        (self.root / f"Probe (2024).en{suffix}").write_bytes(payload.encode("utf-8"))
        first = self.service.get_vtt(self.video, "ext:0")
        return first, self.service.get_vtt(self.video, "ext:0")

    def test_a_crlf_vtt_keeps_its_text_when_served_again(self):
        first, second = self._serve_twice(".vtt", self.VTT)
        for text in (first, second):
            self.assertIn("00:00:01.000 --> 00:00:03.000\nFirst line.", text)
            self.assertIn("00:00:04.000 --> 00:00:06.000\nSecond line.", text)

    def test_a_crlf_srt_keeps_its_text_when_served_again(self):
        first, second = self._serve_twice(".srt", self.SRT)
        for text in (first, second):
            self.assertIn("00:00:01.000 --> 00:00:03.000\nFirst line.", text)

    def test_nothing_carries_a_carriage_return_to_the_browser(self):
        for suffix, payload in ((".vtt", self.VTT), (".srt", self.SRT)):
            with self.subTest(suffix=suffix):
                for old in self.root.glob("Probe (2024).en.*"):
                    old.unlink()
                first, second = self._serve_twice(suffix, payload)
                self.assertNotIn("\r", first)
                self.assertNotIn("\r", second)

    def test_the_cached_copy_is_written_without_carriage_returns(self):
        self._serve_twice(".vtt", self.VTT)
        cached = list((self.root / "cache" / "subtitles").glob("*.vtt"))
        self.assertTrue(cached)
        self.assertNotIn(b"\r", cached[0].read_bytes())

    def test_a_conversion_from_an_older_version_is_not_reused(self):
        # An install that already ran the broken writer has poisoned files in
        # the cache, and nothing would ever rewrite them.
        path = self.service._cache_path(self.video, "emb:0")
        original = subtitles.CACHE_VERSION
        try:
            subtitles.CACHE_VERSION = original + 1
            self.assertNotEqual(self.service._cache_path(self.video, "emb:0"), path)
        finally:
            subtitles.CACHE_VERSION = original


class PlacementTests(unittest.TestCase):
    """Cues sit on the picture, not a fixed distance from the screen edge.

    Reported as "subtitles vanish when the controls hide, only on Thor, only
    on the laptop screen". Thor is 1920x816 and letterboxed; the laptop panel
    is taller than 16:9, which makes the black bar under the picture taller.
    Measured with a 1920x816 file: the old resting position put 30px of a 50px
    cue into the bar at 16:9, and 64-96px - the whole cue - at 16:10 and 3:2.
    Raising it for the controls lifted it back onto the picture, which is why
    it looked like the controls were what made it visible.
    """

    def setUp(self):
        self.code = read("app.js")
        self.subs = read("subtitles.js")
        self.css = read("style.css")
        self.place = body(self.subs, "function placeSubtitleLayer", "function subtitleSignature")

    def test_the_position_is_worked_out_from_the_picture(self):
        self.assertIn("video.videoWidth", self.place)
        self.assertIn("video.videoHeight", self.place)
        self.assertIn("--subtitle-rest", self.place)

    def test_fill_mode_has_no_bar_to_allow_for(self):
        # Fill crops rather than letterboxes, so the inset must be zero there.
        self.assertIn("state.aspect === 'contain'", self.place)

    def test_raised_still_clears_the_control_dock(self):
        self.assertIn("box.height * 0.2", self.place)

    def test_it_is_recomputed_whenever_the_picture_can_move(self):
        # A new file, a window resize, fullscreen and Fit/Fill all move the
        # picture's bottom edge.
        listeners = re.findall(r"video\.addEventListener\('loadedmetadata', \(\) => \{(.*?)\}\);",
                       self.code, re.S)
        self.assertTrue(any("placeSubtitleLayer()" in listener for listener in listeners))
        self.assertIn("else placeSubtitleLayer();", self.code)
        self.assertIn("fullscreenchange', () => { syncFullscreenIcons(); placeSubtitleLayer(); }", self.code)
        aspect = body(self.code, "function toggleAspect", "showToast")
        self.assertIn("placeSubtitleLayer()", aspect)

    def test_the_css_uses_the_measured_position(self):
        rule = body(self.css, ".subtitle-layer {", "}")
        self.assertIn("var(--subtitle-rest", rule)
        raised = body(self.css, ".subtitle-layer.raised {", "}")
        self.assertIn("var(--subtitle-raised", raised)

    def test_nothing_newer_than_the_tv_engine_is_used(self):
        # max()/min()/clamp() in CSS need Chrome 79; the floor is Chrome 55,
        # which is why the arithmetic is done in script.
        for rule in (body(self.css, ".subtitle-layer {", "}"),
                     body(self.css, ".subtitle-layer.raised {", "}")):
            for newer in ("max(", "min(", "clamp("):
                self.assertNotIn(newer, rule)


class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.code = read("app.js")
        self.subs = read("subtitles.js")

    def test_cues_are_fetched_in_the_files_own_timeline(self):
        # An offset in the URL is what tied the cue list to one restart and
        # forced a refetch on the next.
        attach = body(self.subs, "function addSubtitleTrack", "el.video.appendChild")
        self.assertIn("API.subtitle", attach)
        self.assertNotIn("offset=", attach)

    def test_cues_are_looked_up_against_absolute_time(self):
        # video.currentTime restarts at zero on the classic pipe, so it only
        # matched cues while they were re-based to match it.
        frame = body(self.subs, "function renderSubtitleFrame", "function startSubtitleTicker")
        self.assertIn("displayTime()", frame)
        self.assertNotIn("el.video.currentTime", frame)

    def test_a_restart_reuses_the_loaded_cues(self):
        attach = body(self.subs, "function attachSubtitleTracks", "function trackPref")
        self.assertIn("state.subtitleSignature === subtitleSignature(plan)", attach)
        self.assertIn("applyActiveSubtitle();", attach)

    def test_only_a_different_file_throws_the_cues_away(self):
        # clearSubtitleTracks on every restart is what forced the refetch.
        menu = body(self.subs, "function buildSubtitleMenu", "renderSubtitleMenu();")
        self.assertIn("state.subtitleSignature !== subtitleSignature(plan)", menu)

    def test_a_restart_does_not_deselect_the_track(self):
        # Measured: a disabled track drops its cues (readyState 0, cues null),
        # so resetting the choice on every restart forced them to be fetched
        # again even when the file had not changed.
        start = body(self.code, "function startPlayback", "function resolveLanding")
        self.assertNotIn("state.activeSubtitle = 'off'", start)


class FailureTests(unittest.TestCase):
    def setUp(self):
        self.code = read("subtitles.js")

    def test_a_failed_track_is_retried(self):
        add = body(self.code, "function addSubtitleTrack", "function attachSubtitleTracks")
        self.assertIn("addEventListener('error'", add)
        self.assertIn("SUBTITLE_RETRIES[attempt]", add)
        self.assertIn("addSubtitleTrack(plan, track, attempt + 1)", add)

    def test_the_retry_gives_up_and_says_so(self):
        add = body(self.code, "function addSubtitleTrack", "function attachSubtitleTracks")
        self.assertIn("attempt >= SUBTITLE_RETRIES.length", add)
        self.assertIn("showToast", add)

    def test_a_dead_track_element_is_replaced_not_reused(self):
        # Re-enabling a track that failed loads nothing; only a new element
        # fetches again.
        add = body(self.code, "function addSubtitleTrack", "function attachSubtitleTracks")
        self.assertIn("element.remove()", add)

    def test_the_retry_does_not_leave_two_copies(self):
        # A rebuild can land while the retry is waiting; without this guard
        # the browser ended up with two track elements for one track.
        add = body(self.code, "function addSubtitleTrack", "function attachSubtitleTracks")
        self.assertIn("node.dataset.trackId === track.id", add)


class AssAndSyncTests(unittest.TestCase):
    """Pure-Python ASS parsing, embedded start-time rebasing, and unbounded cue lookup."""

    SAMPLE_ASS = (
        "[Script Info]\nPlayResX: 1920\nPlayResY: 1080\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, Bold, Italic, Alignment, MarginV\n"
        "Style: Default,Arial,54,&H00FFFFFF,0,0,2,30\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:05.00,0:00:08.50,Default,,0,0,0,,{\\an8\\i1\\c&H00FF00&}Top Sign\\NLine 2\n"
        "Dialogue: 1,0:00:05.00,0:00:08.50,Default,,0,0,0,,{\\pos(960,270)}Centered\n"
        "Dialogue: 0,0:00:06.00,0:00:07.00,Default,,0,0,0,,{\\p1}m 0 0 l 100 0 100 100{\\p0}\n"
    )

    def test_parse_ass_cues_extracts_alignment_position_styles_and_drops_drawings(self):
        parsed = subtitles.parse_ass_cues(self.SAMPLE_ASS)
        self.assertEqual(parsed["playResX"], 1920)
        self.assertEqual(parsed["playResY"], 1080)
        self.assertEqual(len(parsed["cues"]), 2)
        first, second = parsed["cues"]
        self.assertEqual(first["align"], 8)
        self.assertTrue(first["spans"][0]["i"])
        self.assertEqual(first["spans"][0]["color"], "#00ff00")
        self.assertEqual(first["text"], "Top Sign\nLine 2")
        self.assertEqual(second["pos"], [50.0, 25.0])
        self.assertEqual(second["text"], "Centered")

    def test_ass_to_vtt_converts_without_ffmpeg(self):
        vtt = subtitles.ass_to_vtt(self.SAMPLE_ASS)
        self.assertTrue(vtt.startswith("WEBVTT"))
        self.assertIn("00:00:05.000 --> 00:00:08.500", vtt)
        self.assertIn("Top Sign", vtt)
        self.assertNotIn("m 0 0 l 100", vtt)

    def test_embedded_subtitles_normalize_against_video_start_time(self):
        from unittest import mock
        import subprocess

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "Clip.mkv"
            video.write_bytes(b"x" * 2048)
            tools = mock.Mock(available=True, ffmpeg="ffmpeg", _stop=None)
            service = subtitles.SubtitleService(tools, root / "cache")
            raw_vtt = b"WEBVTT\n\n00:00:02.500 --> 00:00:04.500\nSynced line\n"
            completed = subprocess.CompletedProcess([], 0, stdout=raw_vtt, stderr=b"")
            with mock.patch("litejelly.subtitles.run_quiet", return_value=completed):
                out = service.get_vtt(video, "emb:0", video_start_time=1.5)
            self.assertIn("00:00:01.000 --> 00:00:03.000\nSynced line", out)

    def test_cues_lookup_has_no_8_cue_cap_and_timing_is_per_video(self):
        subs = read("subtitles.js")
        app = read("app.js")
        self.assertNotIn("index - 8", subs)
        self.assertIn("maxEnd", subs)
        self.assertIn("requestVideoFrameCallback", subs)
        self.assertIn("litejelly_timing_by_id", app)
        self.assertNotIn("localStorage.getItem('litejelly_subtitle_offset')", app)

    def test_shift_ass_preserves_tags_and_shifts_dialogue_times(self):
        shifted = subtitles.shift_ass(self.SAMPLE_ASS, -2.0)
        self.assertIn("PlayResX: 1920", shifted)
        self.assertIn("Style: Default,Arial", shifted)
        self.assertIn("Dialogue: 0,0:00:03.00,0:00:06.50,Default,,0,0,0,,{\\an8\\i1\\c&H00FF00&}Top Sign\\NLine 2", shifted)
        self.assertIn("Dialogue: 1,0:00:03.00,0:00:06.50,Default,,0,0,0,,{\\pos(960,270)}Centered", shifted)

    def test_get_ass_and_sidecar_font_listing_and_http_routes(self):
        import http.client
        import json
        import shutil
        import subprocess
        import threading
        from litejelly.config import load_config
        from litejelly.web import Application, create_server

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "media" / "Anime Show"
            media.mkdir(parents=True)
            video = media / "Anime.Show.S01E01.mkv"
            if shutil.which("ffmpeg"):
                font_file = root / "CustomFont.ttf"
                font_file.write_bytes(b"\x00\x01\x00\x00" + b"T" * 64)
                subprocess.run([
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=16x16:d=0.1",
                    "-attach", str(font_file), "-metadata:s:t", "mimetype=application/x-truetype-font",
                    str(video),
                ], check=True)
            else:
                video.write_bytes(b"\x00" * 2048)

            (media / "Anime.Show.S01E01.ass").write_text(self.SAMPLE_ASS, encoding="utf-8")
            sidecar_fonts = media / "fonts"
            sidecar_fonts.mkdir()
            (sidecar_fonts / "Sidecar.otf").write_bytes(b"OTTO" + b"S" * 32)

            (root / "static").symlink_to(STATIC)
            (root / "config.json").write_text(json.dumps({
                "port": 0, "host": "127.0.0.1", "media_dirs": [str(root / "media")],
            }), encoding="utf-8")
            config, _ = load_config(root)
            config.cache_dir.mkdir(parents=True, exist_ok=True)
            app = Application(config)
            app.library.scan(force=True)
            httpd = create_server(app)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                vid = app.library.videos[0].id
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)

                conn.request("GET", f"/api/subtitle?id={vid}&track=ext:0&format=ass")
                r_ass = conn.getresponse()
                ass_body = r_ass.read().decode("utf-8")
                self.assertEqual(r_ass.status, 200)
                self.assertIn("[Events]", ass_body)
                self.assertIn("PlayResX: 1920", ass_body)

                conn.request("GET", f"/api/subtitle/fonts?id={vid}")
                r_fonts = conn.getresponse()
                fonts_payload = json.loads(r_fonts.read())
                self.assertEqual(r_fonts.status, 200)
                font_names = {item["name"] for item in fonts_payload["fonts"]}
                self.assertIn("Sidecar.otf", font_names)
                if shutil.which("ffmpeg"):
                    self.assertIn("CustomFont.ttf", font_names)

                sidecar_url = next(i["url"] for i in fonts_payload["fonts"] if i["name"] == "Sidecar.otf")
                conn.request("GET", sidecar_url)
                r_font = conn.getresponse()
                font_bytes = r_font.read()
                self.assertEqual(r_font.status, 200)
                self.assertEqual(font_bytes, b"OTTO" + b"S" * 32)

                # Traversal attempt must fail cleanly.
                conn.request("GET", f"/media/subfont?id={vid}&f=../Sidecar.otf")
                r_bad = conn.getresponse()
                r_bad.read()
                self.assertEqual(r_bad.status, 404)

                # CSP header includes wasm-unsafe-eval and worker-src self blob:, and WASM has correct MIME.
                conn.request("GET", "/static/vendor/jassub/jassub-worker-modern.wasm")
                r_wasm = conn.getresponse()
                r_wasm.read()
                csp = r_wasm.getheader("Content-Security-Policy") or ""
                self.assertEqual(r_wasm.status, 200)
                self.assertEqual(r_wasm.getheader("Content-Type"), "application/wasm")
                self.assertIn("'wasm-unsafe-eval'", csp)
                self.assertIn("worker-src 'self' blob:", csp)
                conn.close()
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.shutdown()


if __name__ == "__main__":
    unittest.main()
