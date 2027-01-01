"""Exercise the real client with deterministic API replies and a simulated media clock.

Run separately with the optional Playwright environment. These tests do not
certify codec decoding, GPU composition, or playback on a physical device.
"""

from __future__ import annotations

import json
import mimetypes
import re
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "http://litejelly.test"
VIDEO = {
    "id": "fixture", "title": "Fixture Film", "name": "Fixture Film",
    "filename": "Fixture Film.mkv", "category": "movies", "series_id": "",
    "extension": "mkv", "size": 1024, "modified_ts": 1,
    "modified": "2026-01-01T00:00:00Z", "genres": [],
}

MEDIA_CLOCK = """
(() => {
  const media = { time: 0, paused: true, ready: 4, width: 1920, height: 816, source: '', loads: [] };
  window.fixtureMedia = media;
  Object.defineProperties(HTMLMediaElement.prototype, {
    currentTime: { get() { return media.time; }, set(value) { media.time = value; } },
    paused: { get() { return media.paused; } },
    duration: { get() { return 600; } },
    readyState: { get() { return media.ready; } },
    buffered: { get() { return { length: 0 }; } },
    src: { get() { return media.source; }, set(value) { media.source = value; } }
  });
  Object.defineProperties(HTMLVideoElement.prototype, {
    videoWidth: { get() { return media.width; } },
    videoHeight: { get() { return media.height; } }
  });
  HTMLMediaElement.prototype.load = function () {
    media.time = 0;
    media.loads.push(media.source);
  };
  HTMLMediaElement.prototype.play = function () {
    media.paused = false;
    this.dispatchEvent(new Event('play'));
    return Promise.resolve();
  };
  HTMLMediaElement.prototype.pause = function () {
    media.paused = true;
    this.dispatchEvent(new Event('pause'));
  };
})();
"""


def playback_plan(query: dict) -> dict:
    """Return a direct initial plan or a classic-stream restart with a stable resume point."""
    level = query.get("level", ["off"])[0]
    return {
        "id": "fixture", "title": "Fixture Film", "duration": 600,
        "width": 1920, "height": 816, "mode": "direct" if level == "off" else "remux",
        "native_seek": level == "off", "exact_seek": level == "off", "mime": "",
        "url": "/media/fixture?level=" + level, "badge": "Fixture",
        "video_action": "copy", "audio_action": "encode", "quality": "auto",
        "qualities": [{"id": "auto", "label": "Auto", "height": 0}],
        "audio_tracks": [], "audio": -1, "audio_level": level, "subtitles": [],
        "resume": {"position": 120}, "next_id": "", "prev_id": "",
        "skip_segments": [], "skip_pending": False,
    }


class PlayerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """Launch one headless browser without touching the user's Chrome profile."""
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except Exception:
            cls.playwright.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        """Release browser processes after all test contexts have closed."""
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        """Isolate storage, API history, delayed replies and JavaScript errors per test."""
        self.context = self.browser.new_context(viewport={"width": 1280, "height": 800},
                                                reduced_motion="reduce")
        self.addCleanup(self.context.close)
        self.context.tracing.start(screenshots=True, snapshots=True, sources=True)
        self.page = self.context.new_page()
        self.page.set_default_timeout(5000)
        self.context.add_init_script(MEDIA_CLOCK)
        self.requests = []
        self.calls = []
        self.profiles = [{"id": 1, "name": "Home"}]
        self.gone_profiles = set()
        self.pending_plans = []
        self.pending_seeks = []
        self.errors = []
        self.held_plans = False
        self.held_seeks = False
        self.without_clock_guard = False
        self.stall_watch_ms = 0
        self.hung_streams = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.context.route("**/*", self.respond)

    def tearDown(self):
        """Keep failure evidence and reject unexpected application exceptions."""
        for pending in (self.pending_plans, self.pending_seeks, self.hung_streams):
            while pending:
                route, _data = pending.pop()
                route.abort()
        artifacts = ROOT / "test-results" / "browser"
        artifacts.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(artifacts / f"{self._testMethodName}.png"))
        self.context.tracing.stop(path=str(artifacts / f"{self._testMethodName}.zip"))
        self.assertEqual(self.errors, [])

    def respond(self, route):
        """Serve repository assets and fixture APIs; no request can reach a real server."""
        parsed = urlparse(route.request.url)
        query = parse_qs(parsed.query)
        self.requests.append(parsed.path)
        self.calls.append((route.request.method, parsed, route.request.post_data))
        if parsed.netloc != "litejelly.test":
            self.errors.append("Unexpected external request: " + parsed.netloc)
            route.abort()
            return
        if parsed.path == "/" or parsed.path.startswith("/static/"):
            relative = "index.html" if parsed.path == "/" else parsed.path[len("/static/"):]
            target = (ROOT / "static" / relative).resolve()
            if ROOT / "static" not in target.parents or not target.is_file():
                route.fulfill(status=404, body="Missing test asset")
                return
            payload = target.read_bytes()
            if relative in ("app.js", "transport.js"):
                source = payload.decode("utf-8")
                if relative == "app.js":
                    marker = "if (document.readyState === 'loading') {"
                    self.assertEqual(source.count(marker), 1)
                    source = source.replace(marker,
                        "window.fixturePlayer = { state, paintCues, stopSubtitleTicker };\n " + marker)
                if self.without_clock_guard:
                    guard = "if (state.restartAt !== null) return state.restartAt;"
                    self.assertEqual(source.count(guard), 1)
                    source = source.replace(guard, "")
                if self.stall_watch_ms and relative == "transport.js":
                    limit = "const STALL_WATCH_MS = 10000;"
                    self.assertEqual(source.count(limit), 1)
                    source = source.replace(limit, f"const STALL_WATCH_MS = {self.stall_watch_ms};")
                payload = source.encode("utf-8")
            mimetypes.add_type("application/wasm", ".wasm")
            route.fulfill(status=200, body=payload,
                          content_type=mimetypes.guess_type(target.name)[0] or "application/octet-stream")
            return
        if parsed.path == "/api/playback":
            plan = playback_plan(query)
            req_id = query.get("id", [""])[0]
            matched = next((v for v in getattr(self, "library_videos", []) if v.get("id") == req_id), None)
            if matched:
                plan["id"] = matched["id"]
                plan["title"] = matched.get("title") or matched.get("name") or plan["title"]
            if getattr(self, "playback_by_id", None) and req_id in self.playback_by_id:
                plan.update(self.playback_by_id[req_id])
            if getattr(self, "playback_override", None):
                plan.update(self.playback_override)
            if getattr(self, "playback_subtitles", None):
                plan["subtitles"] = self.playback_subtitles
            if self.held_plans:
                self.pending_plans.append((route, plan))
                return
            data = plan
        elif parsed.path == "/api/seekpoint":
            data = {"start": float(query.get("t", [0])[0])}
            if self.held_seeks:
                self.pending_seeks.append((route, data))
                return
        elif parsed.path == "/api/library":
            if query.get("profile", [""])[0] in self.gone_profiles:
                # Deleted in Settings while this screen still held it.
                self.profiles = [p for p in self.profiles
                                 if str(p["id"]) not in self.gone_profiles]
                route.fulfill(status=404, json={"error": "Unknown profile"})
                return
            data = {"videos": getattr(self, "library_videos", [VIDEO]),
                    "progress": getattr(self, "library_progress", {}),
                    "continue_watching": [], "status": {}}
        elif parsed.path == "/api/series":
            series_id = query.get("id", [""])[0]
            videos = [v for v in getattr(self, "library_videos", [VIDEO]) if v.get("series_id") == series_id]
            prog = getattr(self, "library_progress", {})
            lead = videos[0] if videos else {}
            data = {
                "id": series_id,
                "title": lead.get("series_title") or series_id,
                "imdb_rating": lead.get("imdb_rating"),
                "year": lead.get("year"),
                "genres": lead.get("genres") or [],
                "plot": "Series plot",
                "episodes": [
                    {
                        "id": v["id"], "season": v.get("season", 1), "episode": v.get("episode", i + 1),
                        "title": v.get("episode_title") or v["name"], "plot": "", "aired": "",
                        "runtime": 43,
                        "position": (prog.get(v["id"]) or {}).get("position", 0),
                        "duration": (prog.get(v["id"]) or {}).get("duration", 1440),
                        "finished": bool((prog.get(v["id"]) or {}).get("finished", False)),
                        "updated_at": (prog.get(v["id"]) or {}).get("updated_at", 0),
                    }
                    for i, v in enumerate(videos)
                ],
                "cast": [],
            }
        elif parsed.path == "/api/auth/session":
            data = getattr(self, "auth_session_payload", {
                "authenticated": False, "auth_required": False,
                "has_users": False, "has_admin": True, "accounts": [],
            })
        elif parsed.path == "/api/auth/quick-connect":
            data = {"code": "ABC123", "secret": "sec", "qr_svg": "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 10 10'><rect width='10' height='10'/></svg>", "status": "pending"}
        elif parsed.path == "/api/auth/preferences":
            data = {"ok": True, "preferences": {}}
        elif parsed.path == "/api/events":
            route.fulfill(status=200, body=": ok\n\n", content_type="text/event-stream")
            return
        elif parsed.path == "/api/skip":
            data = {"skip_segments": [], "skip_pending": False}
        elif parsed.path == "/media/transcode":
            self.hung_streams.append((route, parse_qs(parsed.query)))
            return
        elif parsed.path == "/api/hls/release":
            data = {"ok": True}
        elif parsed.path == "/media/hls/session":
            anchor = float(query.get("anchor", [0])[0])
            self.hls_sessions = getattr(self, "hls_sessions", [])
            self.hls_sessions.append({"ss": query.get("ss", ["0"])[0], "anchor": anchor,
                                      "client": query.get("client", [""])[0],
                                      "seq": query.get("seq", [""])[0]})
            data = {
                "ok": True, "run_id": f"run{len(self.hls_sessions):013d}",
                "anchor": anchor, "playlist_url": f"/media/hls/run{len(self.hls_sessions):013d}/stream.m3u8",
                "video_start_pts": 0.0, "audio_start_pts": 0.0, "av_delta_ms": 0,
            }
        elif parsed.path == "/api/subtitle":
            fmt = query.get("format", ["vtt"])[0]
            if fmt == "ass":
                ass_text = (
                    "[Script Info]\nPlayResX: 1280\nPlayResY: 720\n\n"
                    "[V4+ Styles]\n"
                    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
                    "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
                    "Alignment, MarginL, MarginR, MarginV, Encoding\n"
                    "Style: Default,Liberation Sans,48,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
                    "0,0,0,0,100,100,0,0,1,2,1,2,20,20,24,1\n\n"
                    "[Events]\n"
                    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                    "Dialogue: 0,0:00:00.00,0:03:00.00,Default,,0,0,0,,{\\an8\\b1}JASSUB Anime Test\n"
                )
                route.fulfill(status=200, body=ass_text, content_type="text/plain; charset=utf-8")
                return
            if fmt == "json":
                route.fulfill(json={
                    "format": "ass-cues", "playResX": 1280, "playResY": 720,
                    "cues": [{"start": 0.0, "end": 180.0, "layer": 0, "align": 8, "pos": None,
                              "spans": [{"text": "Fallback ASS Cue", "i": False, "b": True, "u": False, "s": False, "color": ""}],
                              "text": "Fallback ASS Cue"}],
                })
                return
            route.fulfill(status=200,
                          body="WEBVTT\n\n00:00:01.000 --> 00:00:05.000\nSample dialogue.\n",
                          content_type="text/vtt")
            return
        elif parsed.path == "/api/subtitle/fonts":
            data = {"id": query.get("id", [""])[0], "fonts": []}
        elif parsed.path == "/api/trackers/sheet":
            data = {
                "item_key": query.get("id", [""])[0],
                "title": "Fixture",
                "search_query": "Fixture",
                "kind": "show",
                "seasons": [],
                "season": None,
                "episodes": 0,
                "max_episode": 0,
                "total_episodes": 0,
                "local_progress": 0,
                "applied": None,
                "rows": [],
                "connectable": [],
            }
        elif parsed.path == "/api/extensions/library":
            data = {"items": [], "recent": []}
        elif parsed.path == "/api/profiles":
            data = {"profiles": self.profiles, "default": self.profiles[0]["id"]}
        elif parsed.path == "/api/config":
            data = {"server_name": "LiteJelly", "ffmpeg_available": True,
                    "allow_viewer_identify": True, "is_admin": False}
        elif parsed.path == "/api/library/search":
            data = {
                "ok": True,
                "results": getattr(self, "search_results", [{
                    "source": "AniList",
                    "title": "Spirited Away",
                    "year": 2001,
                    "overview": "A young girl wanders into a world ruled by spirits.",
                    "poster_url": "https://s4.anilist.co/spirited.jpg",
                    "backdrop_url": "",
                    "preview_url": "/api/image?h=abc123",
                }]),
                "needs_key": False,
                "message": "",
            }
        elif parsed.path == "/api/image":
            # Valid 1x1 dark-sky PNG so <img> renders and decodes under CSP img-src 'self'.
            import base64
            png = base64.b64decode(
                b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
                b"+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
            )
            route.fulfill(status=200, body=png, content_type="image/png")
            return
        elif parsed.path == "/api/library/identify":
            body = json.loads(route.request.post_data or "{}")
            self.identify_posts = getattr(self, "identify_posts", [])
            self.identify_posts.append(body)
            for item in getattr(self, "library_videos", []):
                if item["id"] == body.get("video_id"):
                    item["category"] = body.get("kind", "anime")
                    item["title"] = body.get("title", item["title"])
                    item["name"] = body.get("title", item["name"])
            data = {"ok": True, "nfo": "tvshow.nfo",
                    "title": body.get("title", ""), "category": body.get("kind", "anime")}
        elif parsed.path == "/api/trickplay":
            data = {"status": "off"}
        elif parsed.path == "/api/details":
            vid = query.get("id", ["fixture"])[0]
            data = getattr(self, "details_payload", None) or {
                "id": vid,
                "title": "Fixture Film",
                "category": "movies",
                "plot": "A gripping story about streaming on a home network.",
                "genres": ["Drama", "Sci-Fi"],
                "rating": 8.4,
                "year": 2024,
                "runtime": 124,
                "cast": [
                    {"name": "Brad Pitt", "character": "Tyler Durden", "image": "abc123"},
                    {"name": "Helena Carter", "character": "Marla", "image": ""},
                ],
                "metadata": {"plot": "A gripping story about streaming on a home network."},
            }
        elif parsed.path in ("/api/thumbnail", "/api/artwork", "/favicon.ico"):
            route.fulfill(status=404, body="No fixture image")
            return
        elif parsed.path == "/api/playback/diag":
            data = {"ok": True}
        elif parsed.path == "/api/progress":
            body = json.loads(route.request.post_data or "{}")
            self.progress_posts = getattr(self, "progress_posts", [])
            self.progress_posts.append(body)
            data = {"ok": True}
        else:
            self.errors.append("Unexpected fixture route: " + parsed.path)
            route.abort()
            return
        route.fulfill(json=data)

    def open_player(self):
        """Start playback through the home UI and deliver initial metadata explicitly."""
        self.page.goto(ORIGIN)
        self.page.locator("#hero-play").click()
        self.page.wait_for_function("window.fixtureMedia.loads.length === 1")
        self.page.locator("#video-player").dispatch_event("loadedmetadata")
        self.page.locator("#video-player").dispatch_event("canplay")
        self.page.locator("#video-player").dispatch_event("playing")
        self.page.locator("#video-player").dispatch_event("timeupdate")
        expect(self.page.locator("#current-time")).to_have_text("2:00")

    def change_dialogue(self):
        """Dispatch a control action without adding pointer movement or timing delays."""
        order = ["off", "boost", "night"]
        current = self.page.evaluate("window.fixturePlayer.state.audioLevel || 'off'")
        nxt = order[(order.index(current) + 1) % len(order)] if current in order else "boost"
        with self.page.expect_request("**/api/playback?*"):
            self.page.locator(f"#opt-level .opt-pill[data-value='{nxt}']").dispatch_event("click")

    def release(self, pending, index=0):
        """Complete a selected request, allowing deliberate response reordering."""
        route, data = pending.pop(index)
        route.fulfill(json=data)

    def restart_position_during_teardown(self):
        """Return the second restart target while the first awaits its seek response."""
        self.open_player()
        self.held_seeks = True
        self.change_dialogue()
        self.page.wait_for_function("window.fixturePlayer.state.playback.audio_level === 'boost'")
        self.page.evaluate("window.fixtureMedia.time = 0")
        self.change_dialogue()
        self.page.wait_for_function("window.fixturePlayer.state.playback.audio_level === 'night'")
        position = self.page.evaluate("window.fixturePlayer.state.restartAt")
        while self.pending_seeks:
            self.release(self.pending_seeks)
        return position

    def calls_to(self, path):
        """Query strings and bodies of every request the client made to one route."""
        return [(parse_qs(url.query), body) for _method, url, body in self.calls
                if url.path == path]

    def profiles_named(self, path):
        """The profile each request to one route named, None where it named none."""
        return [query.get("profile", [None])[0] for query, _body in self.calls_to(path)]

    def use_two_profiles(self, stored=None):
        self.profiles = [{"id": 1, "name": "Home"}, {"id": 2, "name": "Kids"}]
        if stored is not None:
            self.context.add_init_script(
                "localStorage.setItem('litejelly_viewer', '%d')" % stored)

    def test_one_profile_needs_no_picker(self):
        self.page.goto(ORIGIN)
        expect(self.page.locator("#hero-title")).to_have_text("Fixture Film")
        expect(self.page.locator("#viewer-picker")).to_be_hidden()
        expect(self.page.locator("#viewer-btn")).to_be_hidden()
        self.assertEqual(self.profiles_named("/api/library"), ["1"])

    def test_two_profiles_ask_who_is_watching_and_remember_the_answer(self):
        self.use_two_profiles()
        self.page.goto(ORIGIN)
        expect(self.page.locator("#viewer-picker")).to_be_visible()
        choices = self.page.locator(".viewer-choice")
        expect(choices).to_have_text(["Home", "Kids"])
        expect(choices.first).to_be_focused()
        self.assertEqual(self.calls_to("/api/library"), [])
        # Nobody chosen yet, so Back has nowhere to go.
        self.page.keyboard.press("Escape")
        expect(self.page.locator("#viewer-picker")).to_be_visible()
        self.page.keyboard.press("ArrowRight")
        expect(choices.nth(1)).to_be_focused()
        with self.page.expect_request(lambda request: urlparse(request.url).path == "/api/library"):
            self.page.keyboard.press("Enter")
        expect(self.page.locator("#viewer-picker")).to_be_hidden()
        expect(self.page.locator("#viewer-btn")).to_have_text("Kids")
        self.assertEqual(self.profiles_named("/api/library"), ["2"])

        self.page.reload()
        expect(self.page.locator("#hero-title")).to_have_text("Fixture Film")
        expect(self.page.locator("#viewer-picker")).to_be_hidden()
        expect(self.page.locator("#viewer-btn")).to_have_text("Kids")
        self.assertEqual(self.profiles_named("/api/library"), ["2", "2"])

    def test_the_topbar_switches_profile(self):
        self.use_two_profiles(stored=1)
        self.page.goto(ORIGIN)
        button = self.page.locator("#viewer-btn")
        expect(button).to_have_text("Home")
        button.click()
        expect(self.page.locator(".viewer-choice.is-current")).to_be_focused()
        self.page.keyboard.press("Escape")
        expect(self.page.locator("#viewer-picker")).to_be_hidden()
        expect(button).to_be_focused()
        button.click()
        with self.page.expect_request(lambda request: urlparse(request.url).path == "/api/library"):
            self.page.locator(".viewer-choice", has_text="Kids").click()
        expect(button).to_have_text("Kids")
        self.assertEqual(self.profiles_named("/api/library")[-1], "2")

    def test_playback_and_saved_progress_carry_the_profile(self):
        self.use_two_profiles(stored=2)
        self.open_player()
        self.assertEqual(self.profiles_named("/api/playback")[:1], ["2"])
        self.page.evaluate("window.fixtureMedia.time = 599")
        with self.page.expect_request("**/api/progress") as posted:
            self.page.locator("#video-player").dispatch_event("ended")
        self.assertEqual(json.loads(posted.value.post_data).get("profile"), 2)

    def test_a_profile_deleted_elsewhere_falls_back_quietly(self):
        self.use_two_profiles(stored=2)
        self.gone_profiles = {"2"}
        self.page.goto(ORIGIN)
        expect(self.page.locator("#hero-title")).to_have_text("Fixture Film")
        self.assertEqual(self.profiles_named("/api/library"), ["2", "1"])
        expect(self.page.locator("#toast")).not_to_contain_text("Could not load")
        expect(self.page.locator("#viewer-btn")).to_be_hidden()
        self.assertIsNone(self.page.evaluate("localStorage.getItem('litejelly_viewer')"))

    def test_library_renders_and_searches(self):
        self.page.goto(ORIGIN)
        expect(self.page.locator("#hero-title")).to_have_text("Fixture Film")
        self.page.locator("#search-input").fill("fixture")
        expect(self.page.locator("#video-grid .card")).to_have_count(1)
        self.page.locator("#search-input").fill("not present")
        expect(self.page.locator("#video-grid .card")).to_have_count(0)

    def test_quick_dialogue_changes_keep_the_resume_point(self):
        self.assertEqual(self.restart_position_during_teardown(), 120)
        self.page.wait_for_function("window.fixtureMedia.source.includes('level=night')")
        self.assertIn("ss=120.00", self.page.evaluate("window.fixtureMedia.source"))

    def test_clock_regression_is_detected_by_the_same_journey(self):
        self.without_clock_guard = True
        self.assertEqual(self.restart_position_during_teardown(), 0)

    def test_latest_dialogue_response_wins(self):
        self.open_player()
        self.held_plans = True
        self.change_dialogue()
        self.change_dialogue()
        self.page.wait_for_function("window.fixturePlayer.state.restartToken === 2")
        self.assertEqual(len(self.pending_plans), 2)
        self.release(self.pending_plans, 1)
        self.page.wait_for_function("window.fixtureMedia.source.includes('level=night')")
        self.release(self.pending_plans)
        self.page.evaluate("() => Promise.resolve()")
        self.assertEqual(self.page.evaluate("window.fixturePlayer.state.playback.audio_level"), "night")
        self.assertEqual(self.page.evaluate("window.fixtureMedia.loads.length"), 2)

    def test_subtitles_remain_on_picture_when_controls_hide(self):
        self.open_player()
        self.page.evaluate("""() => {
          fixturePlayer.stopSubtitleTicker();
          fixturePlayer.paintCues([new VTTCue(0, 600, 'Visible subtitle fixture')]);
        }""")
        for width, height in ((1280, 800), (960, 640), (390, 844)):
            with self.subTest(viewport=(width, height)):
                self.page.set_viewport_size({"width": width, "height": height})
                self.page.locator("#video-player").dispatch_event("loadedmetadata")
                for hidden in (False, True):
                    self.page.locator("#player").dispatch_event("mouseleave" if hidden else "mousemove")
                    self.page.wait_for_function(
                        "hidden => document.querySelector('#osd').classList.contains('hidden') === hidden",
                        arg=hidden)
                    self.page.wait_for_function("""() => {
                      const video = document.querySelector('#video-player');
                      const box = video.getBoundingClientRect();
                      const pictureHeight = Math.min(box.height, box.width * video.videoHeight / video.videoWidth);
                      const top = box.top + (box.height - pictureHeight) / 2;
                      const cue = document.querySelector('.subtitle-cue').getBoundingClientRect();
                      return cue.height > 0 && cue.top >= top && cue.bottom <= top + pictureHeight;
                    }""")
                    expect(self.page.locator(".subtitle-cue")).to_be_visible()

    def test_exit_clears_media_and_subtitles(self):
        self.open_player()
        self.page.locator("#player-back-btn").click()
        expect(self.page.locator("#player")).to_be_hidden()
        self.assertIsNone(self.page.evaluate("window.fixturePlayer.state.playback"))
        self.assertIsNone(self.page.evaluate("window.fixturePlayer.state.subtitleTimer"))
        expect(self.page.locator("#subtitle-layer")).to_be_empty()

    def test_exit_while_a_plan_is_loading_does_not_revive_playback(self):
        self.held_plans = True
        self.page.goto(ORIGIN)
        with self.page.expect_request("**/api/playback?*"):
            self.page.locator("#hero-play").click()
        self.page.locator("#player-back-btn").click()
        self.assertEqual(len(self.pending_plans), 1)
        self.release(self.pending_plans)
        self.page.evaluate("() => new Promise(resolve => setTimeout(resolve, 0))")
        expect(self.page.locator("#player")).to_be_hidden()
        self.assertIsNone(self.page.evaluate("window.fixturePlayer.state.playback"))
        self.assertEqual(self.page.evaluate("window.fixtureMedia.source"), "")

    def test_exit_during_restart_discards_the_late_response(self):
        self.open_player()
        self.held_plans = True
        self.change_dialogue()
        self.page.locator("#player-back-btn").click()
        loads = self.page.evaluate("window.fixtureMedia.loads.length")
        self.release(self.pending_plans)
        self.page.evaluate("() => new Promise(resolve => setTimeout(resolve, 0))")
        self.assertIsNone(self.page.evaluate("window.fixturePlayer.state.playback"))
        self.assertEqual(self.page.evaluate("window.fixtureMedia.loads.length"), loads)

    def seek(self, seconds):
        """Commit a seek through the real slider handlers."""
        self.page.locator("#seek-range").evaluate("""(slider, seconds) => {
          slider.value = String(seconds / 600 * 1000);
          slider.dispatchEvent(new Event('input', {bubbles:true}));
          slider.dispatchEvent(new Event('change', {bubbles:true}));
        }""", seconds)

    def test_reversed_seek_responses_keep_the_latest_target(self):
        self.open_player()
        self.change_dialogue()
        self.page.wait_for_function("window.fixtureMedia.source.includes('level=boost')")
        self.held_seeks = True
        with self.page.expect_request("**/api/seekpoint?*"):
            self.seek(240)
        with self.page.expect_request("**/api/seekpoint?*"):
            self.seek(360)
        self.page.evaluate("() => new Promise(resolve => setTimeout(resolve, 0))")
        self.assertEqual(len(self.pending_seeks), 2)
        self.release(self.pending_seeks, 1)
        self.page.wait_for_function("window.fixtureMedia.source.includes('ss=360.00')")
        self.release(self.pending_seeks)
        self.page.evaluate("() => new Promise(resolve => setTimeout(resolve, 0))")
        self.assertIn("ss=360.00", self.page.evaluate("window.fixtureMedia.source"))

    def test_seek_during_plan_request_updates_the_restart_target(self):
        self.open_player()
        self.held_plans = True
        self.change_dialogue()
        self.seek(360)
        self.release(self.pending_plans)
        self.page.wait_for_function("window.fixtureMedia.source.includes('level=boost')")
        self.assertIn("ss=360.00", self.page.evaluate("window.fixtureMedia.source"))

    def test_series_navigation_clears_series_url_and_exposes_back_control(self):
        self.library_videos = [
            VIDEO,
            {
                "id": "ep1", "title": "Star Anime", "name": "Star Anime - 01",
                "filename": "Star Anime S01E01.mkv", "category": "anime",
                "series_id": "star-anime", "series_title": "Star Anime",
                "season": 1, "episode": 1, "episode_title": "Pilot",
                "extension": "mkv", "size": 1024, "modified_ts": 2,
                "modified": "2026-01-02T00:00:00Z", "genres": [],
            },
        ]
        self.page.goto(ORIGIN)
        self.page.locator(".series-card[data-series-id='star-anime']").first.click()
        expect(self.page.locator("#series-hero")).to_be_visible()
        expect(self.page.locator("#series-back")).to_be_visible()
        self.assertIn("series=star-anime", self.page.evaluate("window.location.search"))

        # Clicking Films (or Home / Shows / Anime) must exit the series and drop ?series=.
        self.page.locator("#main-nav .nav-link[data-category='movies']").click()
        expect(self.page.locator("#series-hero")).to_be_hidden()
        self.assertNotIn("series=", self.page.evaluate("window.location.search"))
        self.assertIn("category=movies", self.page.evaluate("window.location.search"))

        # Enter series again and leave via #series-back, then via #brand-home.
        self.page.locator("#main-nav .nav-link[data-category='all']").click()
        self.page.locator(".series-card[data-series-id='star-anime']").first.click()
        expect(self.page.locator("#series-back")).to_be_visible()
        self.page.locator("#series-back").click()
        expect(self.page.locator("#series-hero")).to_be_hidden()
        self.assertNotIn("series=", self.page.evaluate("window.location.search"))

        self.page.locator(".series-card[data-series-id='star-anime']").first.click()
        expect(self.page.locator("#series-hero")).to_be_visible()
        self.page.locator("#brand-home").click()
        expect(self.page.locator("#series-hero")).to_be_hidden()
        self.assertNotIn("series=", self.page.evaluate("window.location.search"))

    def test_unrecognized_identify_modal_and_search(self):
        self.library_videos = [
            VIDEO,
            {
                "id": "unk1", "title": "Xyz", "name": "Xyz",
                "filename": "xyz.mp4", "folder": "random_drop",
                "category": "unrecognized", "series_id": "",
                "extension": "mp4", "size": 1024, "modified_ts": 2,
                "modified": "2026-01-02T00:00:00Z", "genres": [],
            },
        ]
        self.page.goto(ORIGIN)
        expect(self.page.locator("#main-nav .nav-link[data-category='unrecognized']")).to_be_visible()
        expect(self.page.locator(".card-identify-btn[data-id='unk1']").first).to_be_visible()
        expect(self.page.locator(".card-identify-btn[data-id='sample']")).to_have_count(0)

        artifacts = ROOT / "test-results" / "browser"
        artifacts.mkdir(parents=True, exist_ok=True)
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.locator("#main-nav .nav-link[data-category='unrecognized']").click()
        expect(self.page.locator(".card-identify-btn[data-id='unk1']").first).to_be_visible()
        self.page.screenshot(path=str(artifacts / "unrecognized_tab.png"))
        self.page.locator(".card-identify-btn[data-id='unk1']").first.click()
        expect(self.page.locator("#identify-modal")).to_be_visible()
        expect(self.page.locator("#identify-query")).to_have_value("random_drop")

        self.page.locator("#identify-kind-group button[data-kind='anime']").click()
        self.page.locator("#identify-search-btn").click()
        result = self.page.locator("#identify-results .identify-result").first
        expect(result).to_be_visible()
        expect(result).to_contain_text("Spirited Away (2001)")
        self.page.wait_for_function(
            "() => { const img = document.querySelector('#identify-results img'); return img && img.complete && img.naturalWidth > 0; }"
        )
        result.click()
        expect(self.page.locator("#identify-title")).to_have_value("Spirited Away")
        expect(self.page.locator("#identify-year")).to_have_value("2001")

        # Capture visual verification screenshots across desktop, phone, and TV viewports.
        self.page.screenshot(path=str(artifacts / "identify_desktop.png"))
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.screenshot(path=str(artifacts / "identify_phone.png"))
        self.page.set_viewport_size({"width": 1920, "height": 1080})
        self.page.screenshot(path=str(artifacts / "identify_tv.png"))
        self.page.set_viewport_size({"width": 1280, "height": 800})

        self.page.locator("#identify-save").click()
        expect(self.page.locator("#identify-modal")).to_be_hidden()
        self.assertEqual(len(self.identify_posts), 1)
        self.assertEqual(self.identify_posts[0]["scope"], "folder")
        self.assertEqual(self.identify_posts[0]["kind"], "anime")
        self.assertEqual(self.identify_posts[0]["title"], "Spirited Away")
        self.assertEqual(self.identify_posts[0]["year"], 2001)
        expect(self.page.locator(".card-identify-btn[data-id='unk1']")).to_have_count(0)

    def test_clicking_film_card_opens_details_and_cast_before_playing(self):
        artifacts = ROOT / "test-results" / "browser"
        artifacts.mkdir(parents=True, exist_ok=True)
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.goto(ORIGIN)

        # Clicking the film card opens Film Details & Cast instead of playing immediately.
        self.page.locator("#rails .card[data-id='fixture']").first.click()
        expect(self.page.locator("#player")).to_be_hidden()
        expect(self.page.locator("#series-hero")).to_be_visible()
        expect(self.page.locator("#series-title")).to_have_text("Fixture Film")
        expect(self.page.locator("#series-summary")).to_contain_text("gripping story")
        expect(self.page.locator("#series-meta")).to_contain_text("124 min")
        expect(self.page.locator("#cast-section")).to_be_visible()
        expect(self.page.locator("#cast-row .cast-member")).to_have_count(2)
        expect(self.page.locator("#cast-row")).to_contain_text("Brad Pitt")
        expect(self.page.locator("#cast-row")).to_contain_text("Tyler Durden")
        expect(self.page.locator("#episode-list-section")).to_be_hidden()
        self.assertIn("film=fixture", self.page.evaluate("window.location.search"))

        self.page.screenshot(path=str(artifacts / "film_details_desktop.png"))
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.screenshot(path=str(artifacts / "film_details_phone.png"))
        self.page.set_viewport_size({"width": 1280, "height": 800})

        # Clicking Play from Film Details launches playback cleanly.
        self.page.locator("#series-play").click()
        expect(self.page.locator("#player")).to_be_visible()
        self.page.locator("#player-back-btn").click()
        expect(self.page.locator("#player")).to_be_hidden()
        expect(self.page.locator("#series-hero")).to_be_visible()
        self.assertIn("film=fixture", self.page.evaluate("window.location.search"))

        # Clicking Back returns to the library and removes ?film=.
        self.page.locator("#series-back").click()
        expect(self.page.locator("#series-hero")).to_be_hidden()
        self.assertNotIn("film=", self.page.evaluate("window.location.search"))

    def test_auth_signin_password_toggle_and_whos_watching_cards(self):
        self.auth_session_payload = {
            "authenticated": False, "auth_required": True,
            "has_users": True, "has_admin": True,
            "accounts": [
                {"sid": "s1", "username": "alice", "display_name": "Alice", "role": "member", "active": True},
            ],
        }
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.goto(ORIGIN)
        expect(self.page.locator("#auth-profiles-view")).to_be_visible()
        expect(self.page.locator("#auth-account-grid .auth-account-tile")).to_have_count(2)
        expect(self.page.locator("#auth-account-grid")).to_contain_text("Alice")
        expect(self.page.locator("#auth-account-grid")).to_contain_text("Add viewer")

        self.page.locator("#auth-add-account").click()
        expect(self.page.locator("#auth-signin-view")).to_be_visible()
        pw = self.page.locator("#auth-password")
        expect(pw).to_have_attribute("type", "password")
        self.page.locator("#auth-password-toggle").click()
        expect(pw).to_have_attribute("type", "text")
        expect(self.page.locator("#auth-qc-box")).to_be_hidden()
        self.page.locator("#auth-qc-toggle").click()
        expect(self.page.locator("#auth-qc-box")).to_be_visible()
        expect(self.page.locator("#auth-qc-code")).to_have_text("ABC123")

    def test_home_skeleton_handoff_and_tap_pill_glide(self):
        artifacts = ROOT / "test-results" / "browser"
        artifacts.mkdir(parents=True, exist_ok=True)
        # Skeleton markup is layout-matched and hides cleanly once library loads.
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.goto(ORIGIN)
        expect(self.page.locator("#hero")).to_be_visible()
        expect(self.page.locator("#loading")).to_be_hidden()
        expect(self.page.locator("#loading .skeleton-hero")).to_have_count(1)
        expect(self.page.locator("#loading .skeleton-rail .skeleton-card")).to_have_count(4)

        # Tap Pill Glide positions a visible glider behind the active nav item and moves it on click.
        nav_glider = self.page.locator("#main-nav .pill-glider")
        expect(nav_glider).to_have_count(1)
        home_x = self.page.evaluate(
            "() => new DOMMatrix(getComputedStyle(document.querySelector('#main-nav .pill-glider')).transform).m41"
        )
        films_btn = self.page.locator("#main-nav .nav-link[data-category='movies']")
        films_btn.click()
        expect(films_btn).to_have_class(re.compile(r"\bactive\b"))
        moved = self.page.evaluate("""() => {
            const g = document.querySelector('#main-nav .pill-glider');
            const a = document.querySelector('#main-nav .nav-link.active');
            return {
                gx: new DOMMatrix(getComputedStyle(g).transform).m41,
                ax: a.offsetLeft,
                gw: Math.round(parseFloat(g.style.width)),
                aw: a.offsetWidth,
            };
        }""")
        self.assertGreater(moved["gx"], home_x)
        self.assertAlmostEqual(moved["gx"], moved["ax"], delta=2)
        self.assertAlmostEqual(moved["gw"], moved["aw"], delta=2)

        # Watch-state chip group glides as well.
        unwatched_chip = self.page.locator("#watch-chips .chip[data-watch='unwatched']")
        unwatched_chip.click()
        chip_moved = self.page.evaluate("""() => {
            const g = document.querySelector('#watch-chips .pill-glider');
            const a = document.querySelector('#watch-chips .chip.active');
            return { gx: parseFloat(getComputedStyle(g).transform.split(',')[4] || 0), ax: a.offsetLeft };
        }""")
        self.assertAlmostEqual(chip_moved["gx"], chip_moved["ax"], delta=2)

        self.page.locator("#main-nav .nav-link[data-category='all']").click()
        self.page.locator("#watch-chips .chip[data-watch='all']").click()
        self.page.screenshot(path=str(artifacts / "home_phase2_desktop.png"))
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.screenshot(path=str(artifacts / "home_phase2_phone.png"))

    def test_library_search_clear_filter_bar_and_watched_badge(self):
        artifacts = ROOT / "test-results" / "browser"
        artifacts.mkdir(parents=True, exist_ok=True)
        self.library_videos = [
            VIDEO,
            {
                "id": "done_film", "title": "Finished Feature", "name": "Finished Feature",
                "filename": "Finished Feature.mp4", "category": "movies", "series_id": "",
                "extension": "mp4", "size": 2048, "modified_ts": 2,
                "modified": "2026-01-02T00:00:00Z", "genres": ["Drama"],
            },
        ]
        self.library_progress = {"done_film": {"position": 120.0, "duration": 120.0, "finished": True}}
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.goto(ORIGIN)

        # Browse Films and confirm Watched badge is shown without extension/series corner pills.
        self.page.locator("#main-nav .nav-link[data-category='movies']").click()
        expect(self.page.locator("#video-grid .card")).to_have_count(2)
        expect(self.page.locator(".card-badge")).to_have_count(0)
        expect(self.page.locator("#video-grid .card[data-id='done_film'] .card-status")).to_contain_text("Watched")
        expect(self.page.locator("#active-filter-bar")).to_be_hidden()

        # Filter to Unwatched and confirm active filter bar appears & Clear filters resets.
        self.page.locator("#watch-chips .chip[data-watch='unwatched']").click()
        expect(self.page.locator("#active-filter-bar")).to_be_visible()
        expect(self.page.locator("#active-filter-summary")).to_contain_text("Showing 1 result")
        expect(self.page.locator("#active-filter-summary")).to_contain_text("Unwatched")
        self.page.locator("#clear-filters-btn").click()
        expect(self.page.locator("#active-filter-bar")).to_be_hidden()
        expect(self.page.locator("#video-grid .card")).to_have_count(2)

        # Search displays count badge, clear button, and summary bar; clicking clear restores grid.
        search = self.page.locator("#search-input")
        search.fill("Finished")
        expect(self.page.locator("#search-clear")).to_be_visible()
        expect(self.page.locator("#search-badge")).to_have_text("1 item")
        expect(self.page.locator("#active-filter-summary")).to_contain_text('Showing 1 result for "Finished"')
        self.page.screenshot(path=str(artifacts / "library_phase3_desktop.png"))
        self.page.locator("#search-clear").click()
        expect(search).to_have_value("")
        expect(self.page.locator("#search-clear")).to_be_hidden()
        expect(self.page.locator("#active-filter-bar")).to_be_hidden()

    def test_series_detail_theme_studio_and_tracker_modal(self):
        artifacts = ROOT / "test-results" / "browser"
        artifacts.mkdir(parents=True, exist_ok=True)
        self.library_videos = [
            {
                "id": "ep1", "title": "The Mentalist", "name": "Pilot",
                "filename": "The Mentalist S01E01.mkv", "category": "shows",
                "series_id": "ment1", "series_title": "The Mentalist",
                "season": 1, "episode": 1, "episode_title": "Pilot",
                "imdb_rating": 8.8, "year": 2008,
                "extension": "mkv", "size": 1024, "modified_ts": 10,
                "modified": "2026-01-01T00:00:00Z", "genres": ["Crime"],
            },
            {
                "id": "ep1b", "title": "The Mentalist", "name": "Seeing Red",
                "filename": "The Mentalist S01E02.mkv", "category": "shows",
                "series_id": "ment1", "series_title": "The Mentalist",
                "season": 1, "episode": 2, "episode_title": "Seeing Red",
                "imdb_rating": 8.8, "year": 2008,
                "extension": "mkv", "size": 1024, "modified_ts": 15,
                "modified": "2026-01-01T12:00:00Z", "genres": ["Crime"],
            },
            {
                "id": "ep2", "title": "The Mentalist", "name": "Red Hair",
                "filename": "The Mentalist S02E01.mkv", "category": "shows",
                "series_id": "ment1", "series_title": "The Mentalist",
                "season": 2, "episode": 1, "episode_title": "Red Hair",
                "imdb_rating": 8.8, "year": 2008,
                "extension": "mkv", "size": 1024, "modified_ts": 20,
                "modified": "2026-01-02T00:00:00Z", "genres": ["Crime"],
            },
        ]
        self.library_progress = {
            "ep1b": {"position": 420.0, "duration": 1440.0, "finished": False},
        }
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.goto(ORIGIN)

        self.page.locator("#main-nav .nav-link[data-category='shows']").click()
        self.page.locator("#video-grid .series-card").first.click()
        expect(self.page.locator("#series-hero")).to_be_visible()
        expect(self.page.locator("#series-meta .meta-rating")).to_contain_text("8.8")
        expect(self.page.locator("#episode-list-section .episode-head-left #season-chips")).to_be_visible()
        expect(self.page.locator("#season-episode-count")).to_have_text("3 episodes")
        expect(self.page.locator("#season-chips .pill-glider")).to_have_count(1)

        self.page.locator("#season-chips .chip[data-season='1']").click()
        expect(self.page.locator("#season-episode-count")).to_have_text("2 episodes")
        watch_btn = self.page.locator(".episode-watch").nth(0)
        in_prog_btn = self.page.locator(".episode-watch").nth(1)
        expect(watch_btn).to_have_class(re.compile(r"\bis-not-started\b"))
        expect(watch_btn.locator(".watch-tooltip")).to_have_text("Not started")
        expect(in_prog_btn).to_have_class(re.compile(r"\bis-in-progress\b"))
        expect(in_prog_btn.locator(".watch-tooltip")).to_have_text("In progress")
        watch_btn.click()
        expect(watch_btn).to_have_class(re.compile(r"\bis-watched\b"))
        expect(watch_btn.locator(".watch-tooltip")).to_have_text("Watched")
        self.page.screenshot(path=str(artifacts / "series_detail_phase4_desktop.png"))

        # Launch Series episode playback to verify 2-line OSD header & far-right badge.
        self.page.locator("#episode-list .episode-main").first.click()
        expect(self.page.locator("#player")).to_be_visible()
        expect(self.page.locator("#osd-sub")).to_contain_text("The Mentalist")
        expect(self.page.locator("#osd-sub .osd-ep-code")).to_have_text("S01E01")
        expect(self.page.locator("#osd-title")).to_have_text("Pilot")
        # #osd-badge sits outside .osd-title-group on the right edge of .osd-top.
        expect(self.page.locator(".osd-top > #osd-badge")).to_be_visible()
        badge_box = self.page.locator("#osd-badge").bounding_box()
        title_box = self.page.locator("#osd-title").bounding_box()
        self.assertGreater(badge_box["x"], title_box["x"] + title_box["width"])
        self.page.locator("#player-back-btn").click()
        expect(self.page.locator("#player")).to_be_hidden()

        # User dropdown shows active surface tag and opens two-column Theme Studio.
        self.page.locator("#account-btn").click()
        expect(self.page.locator("#menu-theme-tag")).to_have_text("Obsidian")
        self.page.locator("#menu-theme").click()
        expect(self.page.locator("#theme-modal")).to_be_visible()
        self.page.locator("#theme-surface-group button[data-surface='slate']").click()
        self.page.locator("#theme-seed-group button[data-seed='amber']").click()
        expect(self.page.locator("html")).to_have_attribute("data-theme", "slate")
        expect(self.page.locator("#theme-seed-label")).to_have_text("Cinema Amber")
        expect(self.page.locator("#menu-theme-tag")).to_have_text("Slate")
        self.page.screenshot(path=str(artifacts / "themes_studio_phase4_desktop.png"))
        self.page.locator("#theme-done").click()
        expect(self.page.locator("#theme-modal")).to_be_hidden()

        # The Trackers button opens the lazily loaded tracker sheet.
        self.page.locator("#series-tracker-btn").click()
        expect(self.page.locator(".ts-overlay")).to_be_visible()
        self.page.locator(".ts-close").click()
        expect(self.page.locator(".ts-overlay")).to_have_count(0)

    def test_player_paused_idle_overlay_and_subtitle_popover(self):
        artifacts = ROOT / "test-results" / "browser"
        artifacts.mkdir(parents=True, exist_ok=True)
        self.playback_subtitles = [
            {"id": "s1", "label": "English (Full)", "kind": "embedded"},
            {"id": "s2", "label": "Signs / Songs", "kind": "external"},
        ]
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.clock.install()
        self.page.goto(ORIGIN)
        # Advance initial library/event timers cleanly then launch playback.
        self.page.clock.run_for(300)
        self.page.locator("#rails .card[data-id='fixture']").first.click()
        self.page.locator("#series-play").click()
        expect(self.page.locator("#player")).to_be_visible()
        self.page.clock.run_for(200)

        # Pause video: OSD stays up initially, then transitions to Paused Idle Overlay after 15s.
        self.page.evaluate("() => document.getElementById('video-player').pause()")
        expect(self.page.locator("#osd")).not_to_have_class(re.compile(r"\bhidden\b"))
        expect(self.page.locator("#paused-idle-overlay")).to_be_hidden()

        self.page.clock.run_for(15500)
        expect(self.page.locator("#paused-idle-overlay")).to_be_visible()
        expect(self.page.locator("#paused-idle-title")).to_have_text("Fixture Film")
        expect(self.page.locator(".paused-idle-hint")).to_have_count(0)
        content_box = self.page.locator(".paused-idle-content").bounding_box()
        self.assertLess(content_box["x"], 120)
        expect(self.page.locator("#osd")).to_have_class(re.compile(r"\bhidden\b"))
        self.page.screenshot(path=str(artifacts / "player_paused_overlay_phase5.png"))

        # Stationary tap / click on idle overlay dismisses it back to the paused OSD without unpausing.
        self.page.locator("#paused-idle-overlay").dispatch_event("click")
        expect(self.page.locator("#paused-idle-overlay")).to_be_hidden()
        expect(self.page.locator("#osd")).not_to_have_class(re.compile(r"\bhidden\b"))
        self.assertTrue(self.page.evaluate("() => document.getElementById('video-player').paused"))

        # After idling paused again, moving mouse or pressing a key also returns to paused OSD.
        self.page.clock.run_for(15500)
        expect(self.page.locator("#paused-idle-overlay")).to_be_visible()
        self.page.mouse.move(420, 320)
        expect(self.page.locator("#paused-idle-overlay")).to_be_hidden()
        expect(self.page.locator("#osd")).not_to_have_class(re.compile(r"\bhidden\b"))

        self.page.clock.run_for(15500)
        expect(self.page.locator("#paused-idle-overlay")).to_be_visible()
        self.page.keyboard.press("ArrowRight")
        expect(self.page.locator("#paused-idle-overlay")).to_be_hidden()
        expect(self.page.locator("#osd")).not_to_have_class(re.compile(r"\bhidden\b"))

        # Subtitles popover shows track count header and structured track list.
        self.page.locator("#btn-subtitles").click()
        expect(self.page.locator("#subtitle-menu")).to_be_visible()
        expect(self.page.locator("#subtitle-menu .popup-count")).to_have_text("2 tracks")
        self.page.screenshot(path=str(artifacts / "player_subtitles_phase5.png"))

    def test_rapid_seek_clicks_and_keys_accumulate_burst_toast(self):
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.clock.install()
        self.page.goto(ORIGIN)
        self.page.clock.run_for(300)
        self.page.locator("#rails .card[data-id='fixture']").first.click()
        self.page.locator("#series-play").click()
        expect(self.page.locator("#player")).to_be_visible()
        self.page.clock.run_for(200)

        # Rapid taps on Rewind accumulate -10s -> -20s -> -30s.
        rewind = self.page.locator("#btn-rewind")
        rewind.click()
        expect(self.page.locator("#toast")).to_have_text("-10s")
        self.page.clock.run_for(250)
        rewind.click()
        expect(self.page.locator("#toast")).to_have_text("-20s")
        self.page.clock.run_for(250)
        rewind.click()
        expect(self.page.locator("#toast")).to_have_text("-30s")

        # Waiting past the burst window resets the accumulator back to ±10s.
        self.page.clock.run_for(1300)
        self.page.keyboard.press("ArrowRight")
        expect(self.page.locator("#toast")).to_have_text("+10s")
        self.page.clock.run_for(200)
        self.page.keyboard.press("ArrowRight")
        expect(self.page.locator("#toast")).to_have_text("+20s")
        # Tapping opposite direction within burst window reflects net change (+10s).
        self.page.clock.run_for(200)
        self.page.keyboard.press("ArrowLeft")
        expect(self.page.locator("#toast")).to_have_text("+10s")

    def test_hls_seek_to_zero_restarts_from_beginning_and_recovers_on_410(self):
        self.playback_override = {
            "mode": "remux", "native_seek": False, "exact_seek": False,
            "hls_url": "/media/hls/session?id=fixture",
            "resume": {"position": 776.0},
        }
        hls_stub = """
        window.hlsInstances = [];
        window.Hls = class FakeHls {
          static isSupported() { return true; }
          constructor(opts) { this.opts = opts; this.handlers = {}; window.hlsInstances.push(this); }
          on(ev, fn) { (this.handlers[ev] = this.handlers[ev] || []).push(fn); }
          emit(ev, data) { (this.handlers[ev] || []).forEach(fn => fn(ev, data)); }
          loadSource(url) { this.url = url; }
          attachMedia(v) {
            this.video = v;
            setTimeout(() => {
              this.emit('hlsLevelUpdated', { details: { fragments: [{ start: 0, end: 12 }], totalduration: 24 } });
              this.emit('hlsFragLoaded', { frag: { end: 12, stats: { loaded: 4096 } } });
            }, 20);
          }
          startLoad() {}
          recoverMediaError() {}
          destroy() { this.destroyed = true; }
        };
        window.Hls.Events = {
          LEVEL_UPDATED: 'hlsLevelUpdated',
          FRAG_LOADED: 'hlsFragLoaded',
          ERROR: 'hlsError',
        };
        window.Hls.ErrorTypes = { NETWORK_ERROR: 'networkError', MEDIA_ERROR: 'mediaError' };
        """
        self.page.add_init_script(hls_stub)
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.goto(ORIGIN)
        self.page.locator("#rails .card[data-id='fixture']").first.click()
        self.page.locator("#series-play").click()
        expect(self.page.locator("#player")).to_be_visible()
        self.page.wait_for_function("() => window.hlsInstances && window.hlsInstances.length === 1")
        self.assertAlmostEqual(self.hls_sessions[0]["anchor"], 776.0, places=1)
        # Wait until LEVEL_UPDATED populates maxLocalEnd.
        self.page.wait_for_timeout(80)

        # Seeking to 0s when resumed at 776s must spawn a NEW HLS session at 0s (not clamp to local 0 = 776s!).
        self.page.evaluate("""() => {
            const sr = document.getElementById('seek-range');
            sr.value = '0';
            sr.dispatchEvent(new Event('input', { bubbles: true }));
            sr.dispatchEvent(new Event('change', { bubbles: true }));
        }""")
        self.page.wait_for_function("() => window.hlsInstances && window.hlsInstances.length === 2")
        self.assertEqual(self.hls_sessions[1]["ss"], "0.00")
        self.assertEqual(self.hls_sessions[1]["anchor"], 0.0)
        expect(self.page.locator("#current-time")).to_have_text("0:00")

        # Fatal HTTP 410 (stopped/expired HLS session mid-playback) triggers seamless HLS session restart.
        self.page.evaluate("""() => {
            const inst = window.hlsInstances[window.hlsInstances.length - 1];
            inst.emit('hlsError', { fatal: true, type: 'networkError', details: 'fragLoadError', response: { code: 410 } });
        }""")
        self.page.wait_for_function("() => window.hlsInstances && window.hlsInstances.length === 3")

        # Every request names this tab, and leaving the player hands the encoder back.
        self.assertEqual({s["client"] for s in self.hls_sessions}, {self.hls_sessions[0]["client"]})
        self.assertRegex(self.hls_sessions[0]["client"], r"^[a-z0-9]{8,64}$")
        self.assertEqual([s["seq"] for s in self.hls_sessions], ["1", "2", "3"])
        self.assertNotIn("/api/hls/release", self.requests)
        with self.page.expect_request("**/api/hls/release"):
            self.page.locator("#player-back-btn").dispatch_event("click")

    def test_a_stream_that_has_sent_nothing_is_retried_from_the_resume_point(self):
        # Waiting for a free transcode slot outlasts the stall watchdog, and the
        # element still reads zero, which used to restart the film from the start.
        self.stall_watch_ms = 300
        self.playback_override = {
            "mode": "remux", "native_seek": False, "exact_seek": False,
            "mime": 'video/mp4; codecs="flac"', "url": "/media/transcode?id=fixture",
        }
        self.page.add_init_script("""
            window.fixtureMedia.ready = 0;
            URL.createObjectURL = () => 'blob:fixture';
            window.MediaSource = class {
              static isTypeSupported() { return true; }
              constructor() { this.readyState = 'open'; }
              addEventListener(name, fn) { if (name === 'sourceopen') setTimeout(fn, 0); }
              addSourceBuffer() {
                return { updating: false, addEventListener() {}, removeEventListener() {} };
              }
            };
        """)
        self.page.goto(ORIGIN)
        with self.page.expect_request("**/media/transcode?*"):
            self.page.locator("#hero-play").click()
        self.page.wait_for_timeout(350)
        with self.page.expect_request("**/media/transcode?*") as retry:
            self.page.locator("#video-player").dispatch_event("waiting")
        self.assertIn("ss=120.00", retry.value.url)

    def test_jassub_renders_ass_canvas_and_falls_back_cleanly(self):
        self.playback_subtitles = [
            {"id": "ext:0", "label": "English (ASS)", "language": "en",
             "kind": "external", "codec": "ass", "forced": False, "burn_in_only": False},
        ]
        self.open_player()
        expect(self.page.locator("#subtitle-stage canvas.jassub-canvas")).to_be_attached(timeout=10000)
        canvas = self.page.locator("#subtitle-stage canvas.jassub-canvas")
        expect(canvas).to_be_visible()

        # Toggling Off hides the JASSUB canvas cleanly without console errors.
        self.page.locator("#btn-subtitles").click()
        self.page.locator("#subtitle-menu button[data-track-id='off']").click()
        expect(canvas).to_be_hidden()

        # Re-enabling shows JASSUB canvas again.
        self.page.locator("#btn-subtitles").click()
        self.page.locator("#subtitle-menu button[data-track-id='ext:0']").click()
        expect(canvas).to_be_visible()

        # Exiting destroys the worker and removes the canvas.
        self.page.locator("#player-back-btn").click()
        expect(self.page.locator("#subtitle-stage canvas.jassub-canvas")).to_have_count(0)

    def test_back_after_direct_ip_change_stays_on_current_origin(self):
        self.library_videos = [
            VIDEO,
            {
                "id": "ep1", "title": "Star Anime", "name": "Star Anime - 01",
                "filename": "Star Anime S01E01.mkv", "category": "anime",
                "series_id": "star-anime", "series_title": "Star Anime",
                "season": 1, "episode": 1, "episode_title": "Pilot",
                "extension": "mkv", "size": 1024, "modified_ts": 2,
                "modified": "2026-01-02T00:00:00Z", "genres": [],
            },
        ]
        # Previous browser history entry from an old LAN IP (a.b.c.d).
        self.page.route(
            "http://old-ip.test/**",
            lambda route: route.fulfill(status=200, body="<html><body>old ip</body></html>", content_type="text/html"),
        )
        self.page.goto("http://old-ip.test/?series=star-anime&watch=ep1")

        # User edits the address bar IP to the new IP (a.b.c.e) while watching ?series=...&watch=...
        self.page.goto(ORIGIN + "/?series=star-anime&watch=ep1")
        expect(self.page.locator("#player")).to_be_visible()

        # Pressing player back returns to the series page on the new origin.
        self.page.locator("#player-back-btn").click()
        expect(self.page.locator("#player")).to_be_hidden()
        expect(self.page.locator("#series-hero")).to_be_visible()
        self.assertTrue(self.page.url.startswith(ORIGIN + "/"))
        self.assertIn("series=star-anime", self.page.url)

        # Pressing #series-back stays on the new origin's home library instead of history.back() to old-ip.test.
        self.page.locator("#series-back").click()
        expect(self.page.locator("#series-hero")).to_be_hidden()
        self.assertTrue(self.page.url.startswith(ORIGIN + "/"))
        self.assertNotIn("series=", self.page.url)

    def test_next_episode_during_credits_marks_finished_and_series_resume_uses_latest(self):
        self.library_videos = [
            {
                "id": "ep1", "title": "The Mentalist", "name": "Mentalist S04E17",
                "filename": "Mentalist.S04E17.mkv", "category": "shows",
                "series_id": "mentalist", "series_title": "The Mentalist",
                "season": 4, "episode": 17, "episode_title": "Cheap Burgundy",
                "extension": "mp4", "size": 1024, "modified_ts": 1,
                "modified": "2026-01-01T00:00:00Z", "genres": ["Drama"],
            },
            {
                "id": "ep2", "title": "The Mentalist", "name": "Mentalist S04E18",
                "filename": "Mentalist.S04E18.mkv", "category": "shows",
                "series_id": "mentalist", "series_title": "The Mentalist",
                "season": 4, "episode": 18, "episode_title": "Ruddy Cheeks",
                "extension": "mp4", "size": 1024, "modified_ts": 2,
                "modified": "2026-01-02T00:00:00Z", "genres": ["Drama"],
            },
        ]
        # Scenario A: E17 is unfinished at 88% (41m of 46m) but E18 was watched more recently -> Resume picks E18.
        self.library_progress = {
            "ep1": {"video_id": "ep1", "position": 2460, "duration": 2760, "finished": False, "updated_at": 100},
            "ep2": {"video_id": "ep2", "position": 180, "duration": 2760, "finished": False, "updated_at": 200},
        }
        self.playback_by_id = {
            "ep1": {
                "duration": 2760,
                "resume": {"video_id": "ep1", "position": 2460, "duration": 2760, "finished": False},
                "next_id": "ep2",
            },
            "ep2": {
                "duration": 2760,
                "resume": {"video_id": "ep2", "position": 180, "duration": 2760, "finished": False},
                "prev_id": "ep1",
                "next_id": "",
            },
        }
        self.page.goto(ORIGIN + "/?series=mentalist")
        expect(self.page.locator("#series-play")).to_contain_text("Resume S04E18")

        # Scenario B: Watching E17 at 89% (credits) and clicking Next Episode marks E17 finished: true.
        self.progress_posts = []
        self.page.goto(ORIGIN + "/?watch=ep1")
        expect(self.page.locator("#player")).to_be_visible()
        self.page.wait_for_function("() => window.fixturePlayer && window.fixturePlayer.state.playback && window.fixturePlayer.state.playback.id === 'ep1'")
        self.page.evaluate("""() => {
            const v = document.getElementById('video-player');
            Object.defineProperty(v, 'duration', { value: 2760, configurable: true });
            Object.defineProperty(v, 'currentTime', { value: 2460, writable: true, configurable: true });
            window.fixturePlayer.state.offset = 0;
        }""")
        self.page.locator("#btn-next-episode").click()
        self.page.wait_for_function("() => window.fixturePlayer.state.playback && window.fixturePlayer.state.playback.id === 'ep2'")
        ep1_posts = [p for p in getattr(self, "progress_posts", []) if p.get("id") == "ep1"]
        self.assertTrue(any(p.get("finished") is True for p in ep1_posts), ep1_posts)

    def test_phone_fullscreen_tap_anywhere_and_relock_landscape(self):
        self.page.set_viewport_size({"width": 844, "height": 390})
        self.page.add_init_script("""
            (() => {
                window.__fsLog = [];
                let fsEl = null;
                Object.defineProperty(document, 'fullscreenElement', {
                    configurable: true,
                    get: () => fsEl,
                });
                Element.prototype.requestFullscreen = function () {
                    fsEl = this;
                    window.__fsLog.push('requestFullscreen');
                    document.dispatchEvent(new Event('fullscreenchange'));
                    return Promise.resolve();
                };
                document.exitFullscreen = function () {
                    fsEl = null;
                    window.__fsLog.push('exitFullscreen');
                    document.dispatchEvent(new Event('fullscreenchange'));
                    return Promise.resolve();
                };
                const orient = {
                    lock: (mode) => {
                        window.__fsLog.push('lock:' + mode);
                        return Promise.resolve();
                    },
                    unlock: () => {
                        window.__fsLog.push('unlock');
                    },
                };
                Object.defineProperty(screen, 'orientation', {
                    configurable: true,
                    get: () => orient,
                });
            })();
        """)
        self.page.goto(ORIGIN + "/?watch=fixture")
        expect(self.page.locator("#player")).to_be_visible()
        self.assertEqual(
            self.page.evaluate("() => document.documentElement.getAttribute('data-profile')"),
            "phone",
        )
        # Re-entering fullscreen after exiting must re-lock landscape on phone.
        self.page.evaluate("() => document.exitFullscreen()")
        self.assertIn("unlock", self.page.evaluate("() => window.__fsLog"))
        self.page.evaluate("() => { window.__fsLog = []; }")
        self.page.locator("#player-fs-btn").click()
        self.page.wait_for_function("() => window.__fsLog.includes('lock:landscape')")
        log = self.page.evaluate("() => window.__fsLog")
        self.assertIn("requestFullscreen", log)
        self.assertIn("lock:landscape", log)

        # Simulate a hidden OSD during playback and touch taps with synthetic mousemove
        # at top empty bar, right edge, left-lower area, and dead center.
        self.page.evaluate("""
            () => {
                const v = document.getElementById('video-player');
                Object.defineProperty(v, 'paused', { configurable: true, get: () => false });
                window.__pauseCalls = 0;
                v.pause = () => { window.__pauseCalls += 1; };
                document.getElementById('osd').classList.add('hidden');
            }
        """)
        for x, y in [(420, 40), (800, 195), (180, 300)]:
            self.page.evaluate("""
                ([x, y]) => {
                    const player = document.getElementById('player');
                    player.dispatchEvent(new Event('touchstart', { bubbles: true }));
                    player.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, clientX: x, clientY: y }));
                    const target = document.elementFromPoint(x, y);
                    target.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: x, clientY: y }));
                }
            """, [x, y])
            expect(self.page.locator("#osd")).not_to_have_class(re.compile(r"\bhidden\b"))

            self.page.evaluate("""
                ([x, y]) => {
                    const player = document.getElementById('player');
                    player.dispatchEvent(new Event('touchstart', { bubbles: true }));
                    player.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, clientX: x, clientY: y }));
                    const target = document.elementFromPoint(x, y);
                    target.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: x, clientY: y }));
                }
            """, [x, y])
            expect(self.page.locator("#osd")).to_have_class(re.compile(r"\bhidden\b"))

        # Dead center tap when OSD is hidden shows controls without pausing.
        self.page.evaluate("""
            () => {
                const player = document.getElementById('player');
                player.dispatchEvent(new Event('touchstart', { bubbles: true }));
                player.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, clientX: 422, clientY: 195 }));
                const target = document.elementFromPoint(422, 195);
                target.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: 422, clientY: 195 }));
            }
        """)
        expect(self.page.locator("#osd")).not_to_have_class(re.compile(r"\bhidden\b"))
        self.assertEqual(self.page.evaluate("() => window.__pauseCalls"), 0)

    def test_ass_subtitle_starts_without_waiting_for_slow_fonts(self):
        self.playback_subtitles = [
            {"id": "ext:0", "label": "English (ASS)", "language": "en",
             "kind": "external", "codec": "ass", "forced": False, "burn_in_only": False},
        ]
        held_font_routes = []
        self.page.route(
            "**/api/subtitle/fonts*",
            lambda route: held_font_routes.append(route),
        )
        self.open_player()
        # Even while /api/subtitle/fonts is blocked (cold font extraction), JASSUB
        # must start promptly after JASSUB_FONT_WAIT_MS instead of hanging forever.
        expect(self.page.locator("#subtitle-stage canvas.jassub-canvas")).to_be_attached(timeout=6500)
        expect(self.page.locator("#subtitle-stage canvas.jassub-canvas")).to_be_visible()
        self.assertGreaterEqual(len(held_font_routes), 1)
        for route in held_font_routes:
            try:
                route.abort()
            except Exception:
                pass

    def test_mislabeled_ass_vtt_falls_back_immediately_and_hls_recovery_attaches_subs(self):
        self.playback_subtitles = [
            {"id": "ext:0", "label": "English (ASS)", "language": "en",
             "kind": "external", "codec": "ass", "forced": False, "burn_in_only": False},
        ]
        self.page.route(
            "**/api/subtitle?*",
            lambda route: route.fulfill(
                status=200,
                content_type="text/vtt; charset=utf-8",
                body="WEBVTT\n\n00:00:00.000 --> 00:05:00.000\nFallback cue\n",
            ),
        )
        self.open_player()
        # Must parse and reuse the already-downloaded WebVTT directly into JS memory
        # with zero DOM <track> elements and zero 46s retry delay.
        expect(self.page.locator("#subtitle-layer .subtitle-cue")).to_contain_text("Fallback cue", timeout=4000)
        expect(self.page.locator("#video-player track")).to_have_count(0)
        expect(self.page.locator("#subtitle-stage canvas.jassub-canvas")).to_have_count(0)

        # Calling video.load() (as happens on transport fallback) must NOT wipe cues.
        self.page.evaluate("document.getElementById('video-player').load()")
        self.page.wait_for_timeout(150)
        expect(self.page.locator("#subtitle-layer .subtitle-cue")).to_contain_text("Fallback cue")

        # Verify startHlsStream attaches subtitles even when initial=false (HLS recovery path).
        attached = self.page.evaluate("""async () => {
            if (!window.LiteJelly || !window.LiteJelly.startHlsStream) {
                await new Promise((resolve, reject) => {
                    const s = document.createElement('script');
                    s.src = '/static/hls-player.js';
                    s.onload = resolve;
                    s.onerror = reject;
                    document.head.appendChild(s);
                });
            }
            let calls = 0;
            const fakeVideo = document.createElement('video');
            fakeVideo.canPlayType = () => 'probably';
            const prevMS = window.MediaSource;
            window.MediaSource = undefined;
            const op = { active: true };
            const plan = { id: 'hls-rec', hls_url: '/api/hls?id=hls-rec', ext_hls_vod: true };
            try {
                await window.LiteJelly.startHlsStream({
                    plan,
                    target: 0,
                    initial: false,
                    forward: false,
                    operation: op,
                    state: { playback: plan, transport: 'hls', offset: 0 },
                    session: { active: true, current: o => o === op, once: () => {} },
                    video: fakeVideo,
                    hls: { serial: 0, anchor: 0, minLocalStart: 0, maxLocalEnd: 0, lastData: 0, sessionRecoveries: 0 },
                    metrics: {},
                    hlsActive: () => false,
                    isBuffered: () => false,
                    nativeHlsSupported: () => true,
                    teardownHls: () => {},
                    hlsRequestParams: () => '',
                    fallbackFromHls: () => {},
                    recordChunkMetrics: () => {},
                    resolveLanding: async () => ({ ss: '0', landing: 0, verified: true }),
                    beginPlayback: () => {},
                    attachSubtitleTracks: () => { calls += 1; },
                    showBuffering: () => {},
                    showToast: () => {},
                    displayTime: () => 0,
                    onRealign: () => {},
                    onHlsLevels: null
                });
            } finally {
                window.MediaSource = prevMS;
            }
            return calls;
        }""")
        self.assertEqual(attached, 1)

    def test_hls_fatal_codec_error_falls_back_immediately_and_frag_loaded_keeps_budget(self):
        self.open_player()
        result = self.page.evaluate("""async () => {
            if (!window.LiteJelly || !window.LiteJelly.startHlsStream) {
                await new Promise((resolve, reject) => {
                    const s = document.createElement('script');
                    s.src = '/static/hls-player.js';
                    s.onload = resolve;
                    s.onerror = reject;
                    document.head.appendChild(s);
                });
            }
            const handlers = {};
            const fakeHls = function () {};
            fakeHls.isSupported = () => true;
            fakeHls.Events = {
                MANIFEST_PARSED: 'MANIFEST_PARSED',
                LEVEL_UPDATED: 'LEVEL_UPDATED',
                FRAG_LOADED: 'FRAG_LOADED',
                ERROR: 'ERROR'
            };
            fakeHls.ErrorTypes = { MEDIA_ERROR: 'mediaError', NETWORK_ERROR: 'networkError' };
            fakeHls.prototype.on = function (ev, fn) { handlers[ev] = fn; };
            fakeHls.prototype.loadSource = function () {};
            fakeHls.prototype.attachMedia = function () {};
            fakeHls.prototype.destroy = function () {};
            const prevHls = window.Hls;
            const prevMS = window.MediaSource;
            window.Hls = fakeHls;
            window.MediaSource = function () {};
            let fallbacks = 0;
            let lastReason = '';
            const hlsState = { serial: 0, anchor: 0, minLocalStart: 0, maxLocalEnd: 0, lastData: 0, sessionRecoveries: 2 };
            const op = { active: true };
            const plan = { id: 'hls-codec', hls_url: '/api/hls?id=hls-codec', ext_hls_vod: true };
            const video = document.createElement('video');
            let displayT = 0.2;
            try {
                await window.LiteJelly.startHlsStream({
                    plan,
                    target: 0,
                    initial: true,
                    forward: false,
                    operation: op,
                    state: { playback: plan, transport: 'hls', offset: 0 },
                    session: { active: true, current: o => o === op, once: () => {} },
                    video,
                    hls: hlsState,
                    metrics: {},
                    hlsActive: () => true,
                    isBuffered: () => false,
                    nativeHlsSupported: () => false,
                    teardownHls: () => {},
                    hlsRequestParams: () => '',
                    fallbackFromHls: reason => { fallbacks += 1; lastReason = reason; },
                    recordChunkMetrics: () => {},
                    resolveLanding: async () => ({ ss: '0', landing: 0, verified: true }),
                    beginPlayback: () => {},
                    attachSubtitleTracks: () => {},
                    showBuffering: () => {},
                    showToast: () => {},
                    displayTime: () => displayT,
                    onRealign: () => {},
                    onHlsLevels: null
                });
                // Downloading segment 0 at t=0.2 must NOT reset sessionRecoveries.
                handlers.FRAG_LOADED({}, { frag: { stats: { total: 1024 }, end: 4 } });
                const recoveriesAfterEarlyFrag = hlsState.sessionRecoveries;
                // Fatal incompatible codec error must fall back immediately without looping.
                handlers.ERROR({}, { fatal: true, type: 'mediaError', details: 'bufferIncompatibleCodecsError' });
                return { fallbacks, lastReason, recoveriesAfterEarlyFrag };
            } finally {
                window.Hls = prevHls;
                window.MediaSource = prevMS;
            }
        }""")
        self.assertEqual(result["recoveriesAfterEarlyFrag"], 2)
        self.assertEqual(result["fallbacks"], 1)
        self.assertIn("bufferIncompatibleCodecsError", result["lastReason"])

    def test_auto_select_audio_restarts_before_streaming_wrong_track(self):
        self.page.add_init_script("""
            localStorage.setItem('litejelly_tracks', JSON.stringify({
                'show-1': { audio: 'ja' }
            }));
        """)
        self.library_videos = [{
            "id": "ep1", "title": "Show", "name": "Show - 01",
            "filename": "Show S01E01.mkv", "category": "shows",
            "series_id": "show-1", "series_title": "Show",
            "season": 1, "episode": 1, "episode_title": "Pilot",
            "extension": "mkv", "size": 1024, "modified_ts": 2,
            "modified": "2026-01-02T00:00:00Z", "genres": [],
        }]
        self.playback_override = {
            "audio": 0,
            "audio_tracks": [
                {"index": 0, "label": "English", "language": "en", "codec": "aac", "default": True},
                {"index": 1, "label": "Japanese", "language": "ja", "codec": "aac", "default": False},
            ],
        }
        stream_reqs = []
        self.page.on("request", lambda r: stream_reqs.append(r.url) if "/media/hls/session" in r.url or "/media/transcode" in r.url else None)
        self.open_player()
        self.page.wait_for_timeout(500)
        # Must NOT have launched a stream with audio=0 before switching to audio=1.
        wrong_audio = [u for u in stream_reqs if "audio=0" in u]
        self.assertEqual(wrong_audio, [], f"Started stream on wrong audio track: {stream_reqs}")

    def test_mse_fallback_preserves_resume_and_reattaches_subs(self):
        self.open_player()
        result = self.page.evaluate("""async () => {
            if (!window.LiteJelly || !window.LiteJelly.createTransport) {
                await new Promise((resolve, reject) => {
                    const s = document.createElement('script');
                    s.src = '/static/transport.js';
                    s.onload = resolve;
                    s.onerror = reject;
                    document.head.appendChild(s);
                });
            }
            const video = document.createElement('video');
            const plan = {
                id: 'vid-51',
                mode: 'remux',
                mime: 'video/mp4; codecs="hvc1.2.4.L120.B0, mp4a.40.2"',
                url: '/media/transcode?id=vid-51',
                hls_url: '',
                native_seek: false,
                exact_seek: true,
                duration: 2400
            };
            const state = { playback: plan, transport: 'mse', offset: 0 };
            const session = {
                active: true,
                target: 1943.0,
                next: () => ({ cleanups: [] }),
                cancel: () => {},
                current: () => true,
                once: () => {}
            };
            const attachCalls = [];
            let lastLandingTarget = null;
            const prevMS = window.MediaSource;
            const prevCreateObj = URL.createObjectURL;
            const prevRevokeObj = URL.revokeObjectURL;
            let bufListeners = {};
            class FakeSourceBuffer {
                addEventListener(ev, fn) { bufListeners[ev] = fn; }
                removeEventListener() {}
            }
            class FakeMediaSource {
                constructor() { this.readyState = 'open'; this.duration = 0; }
                static isTypeSupported() { return true; }
                addEventListener(ev, fn) { if (ev === 'sourceopen') setTimeout(fn, 0); }
                addSourceBuffer() { throw new Error('force SourceBuffer error'); }
            }
            window.MediaSource = FakeMediaSource;
            URL.createObjectURL = () => 'blob:fake';
            URL.revokeObjectURL = () => {};
            try {
                const t = window.LiteJelly.createTransport({
                    video,
                    state,
                    session,
                    osdBadge: null,
                    displayTime: () => 0, // Video element has not started yet (readyState 0).
                    displayDuration: () => 2400,
                    resolveLanding: async (p, target) => {
                        lastLandingTarget = target;
                        return { ss: String(target), landing: target, verified: true };
                    },
                    beginPlayback: () => {},
                    attachSubtitleTracks: force => { attachCalls.push(!!force); },
                    describePipeline: () => '',
                    onRealign: () => {},
                    showBuffering: () => {},
                    showToast: () => {}
                });
                await t.load(1943.0, true, false);
                await new Promise(r => setTimeout(r, 30));
                // Trigger fallback when video.currentTime is 0 and session.target is 1943.0.
                t.handleError(4);
                await new Promise(r => setTimeout(r, 30));
                return { transport: state.transport, lastLandingTarget, attachCalls };
            } finally {
                window.MediaSource = prevMS;
                URL.createObjectURL = prevCreateObj;
                URL.revokeObjectURL = prevRevokeObj;
            }
        }""")
        self.assertEqual(result["transport"], "classic")
        self.assertEqual(result["lastLandingTarget"], 1943.0)
        self.assertIn(True, result["attachCalls"])

    def test_vtt_parser_handles_formatting_xss_video_load_and_stats(self):
        vtt_body = (
            "\ufeffWEBVTT\r\n\r\n"
            "NOTE comment block\r\n\r\n"
            "STYLE\r\n::cue { color: white; }\r\n\r\n"
            "cue-1\r\n"
            "00:00.000 --> 05:00.000 align:center\r\n"
            "<v Speaker><i>Hello</i> &amp; <c.yellow><b>world</b></c>\r\n"
            "<img src=x onerror=window.__xss=1>Line two\r\n\r\n"
            "00:06:00.000 --> 00:06:10.000\r\n"
            "Second cue\r\n"
        )
        self.playback_subtitles = [
            {"id": "ext:0", "label": "English", "language": "en",
             "kind": "external", "codec": "webvtt", "forced": False, "burn_in_only": False},
        ]
        self.page.route(
            "**/api/subtitle?*",
            lambda route: route.fulfill(
                status=200,
                content_type="text/vtt; charset=utf-8",
                body=vtt_body,
            ),
        )
        self.open_player()
        cue = self.page.locator("#subtitle-layer .subtitle-cue").first
        expect(cue).to_contain_text("Hello & world", timeout=4000)
        expect(cue).to_contain_text("Line two")
        expect(cue.locator("i")).to_have_text("Hello")
        expect(cue.locator("b")).to_have_text("world")
        expect(cue.locator("br")).to_have_count(1)
        expect(self.page.locator("#subtitle-layer img")).to_have_count(0)
        self.assertIsNone(self.page.evaluate("window.__xss"))
        expect(self.page.locator("#video-player track")).to_have_count(0)

        # Calling video.load() must NOT lose cues.
        self.page.evaluate("document.getElementById('video-player').load()")
        self.page.wait_for_timeout(150)
        expect(cue).to_contain_text("Hello & world")

        # Stats overlay must read real JS-store cue count, source format, renderer, and stay single-line.
        self.page.click("#btn-options")
        self.page.click("#btn-stats")
        expect(self.page.locator("#stats-grid")).to_contain_text("[vtt]", timeout=4000)
        expect(self.page.locator("#stats-grid")).to_contain_text("WebVTT (external)")
        expect(self.page.locator("#stats-grid")).to_contain_text("VTT-DOM")
        expect(self.page.locator("#stats-grid")).to_contain_text("(2 cues)")
        wrap_check = self.page.evaluate("""() => {
            const dds = Array.from(document.querySelectorAll('#stats-grid dd'));
            return dds.every(dd => getComputedStyle(dd).whiteSpace === 'nowrap' && dd.classList.contains('stats-value'));
        }""")
        self.assertTrue(wrap_check)

    def test_phase2_state_machine_per_video_budget_and_cleanup(self):
        self.open_player()
        result = self.page.evaluate("""async () => {
            const loadScript = src => new Promise((resolve, reject) => {
                const s = document.createElement('script');
                s.src = src;
                s.onload = resolve;
                s.onerror = reject;
                document.head.appendChild(s);
            });
            if (!window.LiteJelly || !window.LiteJelly.createTransport) await loadScript('/static/transport.js');
            if (!window.LiteJelly || !window.LiteJelly.startHlsStream) await loadScript('/static/hls-player.js');

            // 1. Per-video failure budget reset & state machine transitions
            const video = document.createElement('video');
            Object.defineProperty(video, 'readyState', { value: 0, configurable: true });
            Object.defineProperty(video, 'currentTime', { value: 0, writable: true, configurable: true });
            const planA = {
                id: 'ep-a', mode: 'remux', mime: 'video/mp4; codecs="avc1.4d401f, mp4a.40.2"',
                url: '/media/transcode?id=ep-a', hls_url: '/media/hls/session?id=ep-a',
                native_seek: false, exact_seek: true, duration: 1200
            };
            const planB = {
                id: 'ep-b', mode: 'remux', mime: 'video/mp4; codecs="avc1.4d401f, mp4a.40.2"',
                url: '/media/transcode?id=ep-b', hls_url: '/media/hls/session?id=ep-b',
                native_seek: false, exact_seek: true, duration: 1200
            };
            const state = { playback: planA, transport: 'hls', offset: 0, restartAt: null, pendingSeek: null };
            const opCancelLog = [];
            const session = {
                active: true,
                target: 420.0,
                next: kind => ({ kind, cleanups: [], signal: undefined }),
                cancel: kind => opCancelLog.push('cancel:' + kind),
                current: () => true,
                once: () => {}
            };
            const prevFetch = window.fetch;
            const prevMS = window.MediaSource;
            const prevHls = window.Hls;
            const prevCreateObj = URL.createObjectURL;
            const prevRevokeObj = URL.revokeObjectURL;
            const fakeHls = function () {};
            fakeHls.isSupported = () => true;
            fakeHls.Events = { MANIFEST_PARSED: 'M', LEVEL_UPDATED: 'L', FRAG_LOADED: 'F', ERROR: 'E' };
            fakeHls.ErrorTypes = { MEDIA_ERROR: 'm', NETWORK_ERROR: 'n' };
            fakeHls.prototype.on = function () {};
            fakeHls.prototype.loadSource = function () {};
            fakeHls.prototype.attachMedia = function () {};
            fakeHls.prototype.destroy = function () {};
            window.Hls = fakeHls;
            window.MediaSource = class {
                static isTypeSupported() { return true; }
                constructor() { this.readyState = 'open'; }
                addEventListener() {}
            };
            URL.createObjectURL = () => 'blob:fake';
            URL.revokeObjectURL = () => {};
            let sessCalls = 0;
            window.fetch = async url => {
                if (String(url).includes('/media/hls/session')) {
                    sessCalls += 1;
                    // First call for ep-a fails; ep-b succeeds
                    if (String(url).includes('id=ep-a')) {
                        return { ok: false, status: 500, json: async () => ({}) };
                    }
                    return { ok: true, status: 200, json: async () => ({ ok: true, playlist_url: '/hls/b.m3u8', anchor: 0 }) };
                }
                return { ok: false, status: 500, json: async () => ({}) };
            };
            try {
                const t = window.LiteJelly.createTransport({
                    video, state, session, osdBadge: null,
                    displayTime: () => 0,
                    displayDuration: () => 1200,
                    resolveLanding: async (p, target) => ({ ss: String(target), landing: target, verified: true }),
                    beginPlayback: () => {},
                    attachSubtitleTracks: () => {},
                    describePipeline: () => '',
                    onRealign: () => {},
                    showBuffering: () => {},
                    showToast: () => {}
                });
                await t.load(420.0, true, false);
                const fcA = t.getFailureCounts();
                const afterEpAFail = { hls: fcA.hls, mse: fcA.mse, transport: state.transport, resume: t.resumeTime() };
                // Trigger a second failure on ep-a through the real path.
                state.transport = 'hls';
                t.handleError(4);
                // Now switch to ep-b: per-video budget MUST reset and pick HLS again.
                state.playback = planB;
                session.target = 10.0;
                await t.load(10.0, true, false);
                const diagB = t.getDiagnostics();
                const fcB = t.getFailureCounts();
                const afterEpB = {
                    hls: fcB.hls,
                    mse: fcB.mse,
                    transport: state.transport,
                    phase: diagB.phase,
                    transitions: diagB.transitions.map(x => x.to)
                };

                // 2. Verify hls.busyRetries resets after healthy 200 following a 503.
                const hlsState = { serial: 0, anchor: 0, minLocalStart: 0, maxLocalEnd: 0, lastData: 0, busyRetries: 0 };
                let busyAttempts = 0;
                window.fetch = async () => {
                    busyAttempts += 1;
                    if (busyAttempts === 1) return { ok: false, status: 503, json: async () => ({}) };
                    return { ok: true, status: 200, json: async () => ({ ok: true, playlist_url: '/hls/ok.m3u8', anchor: 0 }) };
                };
                const op2 = { active: true };
                await window.LiteJelly.startHlsStream({
                    plan: planB, target: 0, initial: true, forward: false, operation: op2,
                    state: { playback: planB, transport: 'hls', offset: 0 },
                    session: { active: true, current: o => o === op2, once: () => {} },
                    video: document.createElement('video'), hls: hlsState, metrics: {},
                    hlsActive: () => true, isBuffered: () => false, nativeHlsSupported: () => false,
                    teardownHls: () => {}, hlsRequestParams: () => '', fallbackFromHls: () => {},
                    recordChunkMetrics: () => {},
                    resolveLanding: async () => ({ ss: '0', landing: 0, verified: true }),
                    beginPlayback: () => {}, attachSubtitleTracks: () => {},
                    showBuffering: () => {}, showToast: () => {}, displayTime: () => 0,
                    onRealign: () => {}, onHlsLevels: null
                });
                return { afterEpAFail, afterEpB, busyAttempts, busyRetriesAfterOk: hlsState.busyRetries };
            } finally {
                window.fetch = prevFetch;
                window.MediaSource = prevMS;
                window.Hls = prevHls;
                URL.createObjectURL = prevCreateObj;
                URL.revokeObjectURL = prevRevokeObj;
            }
        }""")
        self.assertEqual(result["afterEpAFail"]["resume"], 420.0)
        self.assertGreaterEqual(result["afterEpAFail"]["hls"], 1)
        self.assertEqual(result["afterEpB"]["hls"], 0)
        self.assertEqual(result["afterEpB"]["mse"], 0)
        self.assertEqual(result["afterEpB"]["transport"], "hls")
        self.assertIn("LOADING", result["afterEpB"]["transitions"])
        self.assertIn("FALLING_BACK", result["afterEpB"]["transitions"])
        self.assertEqual(result["busyAttempts"], 2)
        self.assertEqual(result["busyRetriesAfterOk"], 0)

    def test_phase3_codec_error_falls_back_to_transcode_once_and_probes_hevc10(self):
        self.open_player()
        result = self.page.evaluate("""async () => {
            const loadScript = src => new Promise((resolve, reject) => {
                const s = document.createElement('script');
                s.src = src;
                s.onload = resolve;
                s.onerror = reject;
                document.head.appendChild(s);
            });
            if (!window.LiteJelly || !window.LiteJelly.createTransport) await loadScript('/static/transport.js');
            if (!window.LiteJelly || !window.LiteJelly.startHlsStream) await loadScript('/static/hls-player.js');
            const video = document.createElement('video');
            Object.defineProperty(video, 'readyState', { value: 0, configurable: true });
            Object.defineProperty(video, 'currentTime', { value: 0, writable: true, configurable: true });
            const remuxPlan = {
                id: 'vid-hevc10', mode: 'remux', video_action: 'copy',
                mime: 'video/mp4; codecs="hvc1.2.4.L120.B0, mp4a.40.2"',
                url: '/media/transcode?id=vid-hevc10',
                hls_url: '/media/hls/session?id=vid-hevc10',
                native_seek: false, exact_seek: true, duration: 1200
            };
            const state = { playback: remuxPlan, transport: 'hls', offset: 0, restartAt: null, pendingSeek: null };
            const session = {
                active: true, target: 315.0,
                next: kind => ({ kind, cleanups: [] }),
                cancel: () => {}, current: () => true, once: () => {}
            };
            const codecFallbacks = [];
            const prevHls = window.Hls;
            const prevMS = window.MediaSource;
            const prevFetch = window.fetch;
            const prevCreateObj = URL.createObjectURL;
            const prevRevokeObj = URL.revokeObjectURL;
            const handlers = {};
            const fakeHls = function () {};
            fakeHls.isSupported = () => true;
            fakeHls.Events = { MANIFEST_PARSED: 'MANIFEST_PARSED', LEVEL_UPDATED: 'LEVEL_UPDATED', FRAG_LOADED: 'FRAG_LOADED', ERROR: 'ERROR' };
            fakeHls.ErrorTypes = { MEDIA_ERROR: 'mediaError', NETWORK_ERROR: 'networkError' };
            fakeHls.prototype.on = function (ev, fn) { handlers[ev] = fn; };
            fakeHls.prototype.loadSource = function () {};
            fakeHls.prototype.attachMedia = function () {};
            fakeHls.prototype.destroy = function () {};
            window.Hls = fakeHls;
            window.MediaSource = class {
                static isTypeSupported() { return true; }
                constructor() { this.readyState = 'open'; }
                addEventListener() {}
            };
            URL.createObjectURL = () => 'blob:fake';
            URL.revokeObjectURL = () => {};
            window.fetch = async () => ({ ok: true, status: 200, json: async () => ({ ok: true, playlist_url: '/hls/x.m3u8', anchor: 0 }) });
            try {
                const t = window.LiteJelly.createTransport({
                    video, state, session, osdBadge: null,
                    displayTime: () => 0, displayDuration: () => 1200,
                    resolveLanding: async (p, target) => ({ ss: String(target), landing: target, verified: true }),
                    beginPlayback: () => {}, attachSubtitleTracks: () => {},
                    describePipeline: () => '', onRealign: () => {},
                    onCodecFallback: (at, reason) => { codecFallbacks.push({ at, reason }); },
                    showBuffering: () => {}, showToast: () => {}
                });
                await t.load(315.0, true, false);
                // Fatal bufferAppendingError on remux MUST escape straight to transcode with resumeTime intact.
                handlers.ERROR({}, { fatal: true, type: 'mediaError', details: 'bufferAppendingError' });
                const firstCount = codecFallbacks.length;
                // Second codec error on the same video MUST NOT loop onCodecFallback.
                state.transport = 'hls';
                await t.load(315.0, false, false);
                handlers.ERROR({}, { fatal: true, type: 'mediaError', details: 'bufferAppendingError' });
                const secondCount = codecFallbacks.length;
                // Transcode plan error must NOT call onCodecFallback.
                const tcPlan = Object.assign({}, remuxPlan, { id: 'vid-tc', mode: 'transcode', video_action: 'encode' });
                state.playback = tcPlan;
                state.transport = 'hls';
                await t.load(10.0, true, false);
                handlers.ERROR({}, { fatal: true, type: 'mediaError', details: 'bufferAppendingError' });
                return { codecFallbacks, firstCount, secondCount, afterTranscodeErr: codecFallbacks.length, lastTransport: state.transport };
            } finally {
                window.Hls = prevHls;
                window.MediaSource = prevMS;
                window.fetch = prevFetch;
                URL.createObjectURL = prevCreateObj;
                URL.revokeObjectURL = prevRevokeObj;
            }
        }""")
        self.assertEqual(result["firstCount"], 1)
        self.assertEqual(result["codecFallbacks"][0]["at"], 315.0)
        self.assertIn("bufferAppendingError", result["codecFallbacks"][0]["reason"])
        self.assertEqual(result["secondCount"], 1)
        self.assertEqual(result["afterTranscodeErr"], 1)

    def test_phase4_frag_load_progress_refreshes_stall_clock_and_reports_diag(self):
        self.open_player()
        result = self.page.evaluate("""async () => {
            const loadScript = src => new Promise((resolve, reject) => {
                const s = document.createElement('script');
                s.src = src;
                s.onload = resolve;
                s.onerror = reject;
                document.head.appendChild(s);
            });
            if (!window.LiteJelly || !window.LiteJelly.createTransport) await loadScript('/static/transport.js');
            if (!window.LiteJelly || !window.LiteJelly.startHlsStream) await loadScript('/static/hls-player.js');
            const handlers = {};
            const fakeHls = function () {};
            fakeHls.isSupported = () => true;
            fakeHls.Events = {
                MANIFEST_PARSED: 'MANIFEST_PARSED',
                LEVEL_UPDATED: 'LEVEL_UPDATED',
                FRAG_LOADED: 'FRAG_LOADED',
                FRAG_LOAD_PROGRESS: 'FRAG_LOAD_PROGRESS',
                ERROR: 'ERROR'
            };
            fakeHls.ErrorTypes = { MEDIA_ERROR: 'mediaError', NETWORK_ERROR: 'networkError' };
            fakeHls.prototype.on = function (ev, fn) { handlers[ev] = fn; };
            fakeHls.prototype.loadSource = function () {};
            fakeHls.prototype.attachMedia = function () {};
            fakeHls.prototype.destroy = function () {};
            const prevHls = window.Hls;
            const prevMS = window.MediaSource;
            const prevFetch = window.fetch;
            const reports = [];
            window.Hls = fakeHls;
            window.MediaSource = class {
                static isTypeSupported() { return true; }
                constructor() { this.readyState = 'open'; }
                addEventListener() {}
            };
            window.fetch = async () => ({ ok: true, status: 200, json: async () => ({ ok: true, playlist_url: '/hls/p.m3u8', anchor: 0 }) });
            try {
                const hlsState = { serial: 0, anchor: 0, minLocalStart: 0, maxLocalEnd: 0, lastData: 1 };
                const op = { active: true };
                const plan = { id: 'hotspot-1', mode: 'remux', video_action: 'copy', video_codec: 'hevc', audio_codec: 'eac3', hls_url: '/media/hls/session?id=hotspot-1' };
                const video = document.createElement('video');
                await window.LiteJelly.startHlsStream({
                    plan, target: 0, initial: true, forward: false, operation: op,
                    state: { playback: plan, transport: 'hls', offset: 0 },
                    session: { active: true, current: o => o === op, once: () => {} },
                    video, hls: hlsState, metrics: {},
                    hlsActive: () => true, isBuffered: () => false, nativeHlsSupported: () => false,
                    teardownHls: () => {}, hlsRequestParams: () => '', fallbackFromHls: () => {},
                    recordChunkMetrics: () => {},
                    resolveLanding: async () => ({ ss: '0', landing: 0, verified: true }),
                    beginPlayback: () => {}, attachSubtitleTracks: () => {},
                    showBuffering: () => {}, showToast: () => {}, displayTime: () => 0,
                    onRealign: () => {}, onHlsLevels: null
                });
                hlsState.lastData = 1000;
                handlers.FRAG_LOAD_PROGRESS({}, { stats: { loaded: 65536 } });
                const refreshed = hlsState.lastData > 1000;

                // Trigger a fatal fallback through createTransport and verify PII-free reportDiag payload.
                const tState = { playback: plan, transport: 'hls', offset: 0, restartAt: null, pendingSeek: null };
                const tSession = { active: true, target: 245.5, next: k => ({ kind: k, cleanups: [] }), cancel: () => {}, current: () => true, once: () => {} };
                const t = window.LiteJelly.createTransport({
                    video, state: tState, session: tSession, osdBadge: null,
                    displayTime: () => 0, displayDuration: () => 1200,
                    resolveLanding: async (p, target) => ({ ss: String(target), landing: target, verified: true }),
                    beginPlayback: () => {}, attachSubtitleTracks: () => {},
                    describePipeline: () => '', onRealign: () => {},
                    onCodecFallback: () => {},
                    reportDiag: p => reports.push(p),
                    showBuffering: () => {}, showToast: () => {}
                });
                await t.load(245.5, true, false);
                handlers.ERROR({}, { fatal: true, type: 'mediaError', details: 'bufferAppendingError' });
                return { refreshed, reports };
            } finally {
                window.Hls = prevHls;
                window.MediaSource = prevMS;
                window.fetch = prevFetch;
            }
        }""")
        self.assertTrue(result["refreshed"])
        self.assertEqual(len(result["reports"]), 1)
        self.assertEqual(result["reports"][0]["from_mode"], "hls")
        self.assertEqual(result["reports"][0]["to_mode"], "transcode")
        self.assertEqual(result["reports"][0]["codec"], "hevc/eac3")
        self.assertIn("bufferAppendingError", result["reports"][0]["reason"])

    def test_advanced_options_glide_pills_and_hover_info(self):
        self.open_player()
        self.page.click("#btn-options")
        expect(self.page.locator("#options-menu")).to_be_visible()
        # Programmatic focus on menu open must NOT auto-open the tooltip bubble.
        self.page.wait_for_timeout(550)
        expect(self.page.locator("#lj-tooltip")).to_be_hidden()
        self.page.locator("#opt-speed .opt-pill[data-value='1.5']").hover()
        expect(self.page.locator("#lj-tooltip")).to_be_visible(timeout=1500)
        expect(self.page.locator("#lj-tooltip")).to_contain_text("1.5×")
        self.page.locator("#opt-speed .opt-pill[data-value='1.5']").click()
        expect(self.page.locator("#lj-tooltip")).to_be_hidden()
        expect(self.page.locator("#opt-speed .opt-pill[data-value='1.5']")).to_have_attribute("aria-checked", "true")
        self.assertEqual(self.page.evaluate("document.getElementById('video-player').playbackRate"), 1.5)
        # Shortcut keycap badge appears inside the bubble for Stats.
        self.page.locator("#btn-stats").hover()
        expect(self.page.locator("#lj-tooltip")).to_be_visible(timeout=1500)
        expect(self.page.locator("#lj-tooltip .lj-tooltip-key")).to_have_text("I")
        # Picture framing pill switches object-fit directly.
        self.page.locator("#opt-aspect .opt-pill[data-value='cover']").click()
        expect(self.page.locator("#opt-aspect .opt-pill[data-value='cover']")).to_have_attribute("aria-checked", "true")
        self.assertEqual(self.page.evaluate("document.getElementById('video-player').style.objectFit"), "cover")
        # Streaming mode pill exposes Auto | HLS | MSE | Classic and persists selection.
        self.page.locator("#opt-transport .opt-pill[data-value='mse']").click()
        expect(self.page.locator("#opt-transport .opt-pill[data-value='mse']")).to_have_attribute("aria-checked", "true")
        self.assertEqual(self.page.evaluate("localStorage.getItem('litejelly_transport')"), "mse")
        self.page.locator("#opt-transport .opt-pill[data-value='hls']").click()
        expect(self.page.locator("#opt-transport .opt-pill[data-value='hls']")).to_have_attribute("aria-checked", "true")
        self.assertEqual(self.page.evaluate("localStorage.getItem('litejelly_transport')"), "hls")
        # Verify transport.load() honors explicit 'mse' preference even when hls_url exists.
        chosen = self.page.evaluate("""async () => {
            if (!window.LiteJelly || !window.LiteJelly.createTransport) {
                await new Promise((resolve, reject) => {
                    const s = document.createElement('script');
                    s.src = '/static/transport.js';
                    s.onload = resolve;
                    s.onerror = reject;
                    document.head.appendChild(s);
                });
            }
            const prevMS = window.MediaSource;
            const prevCreateObj = URL.createObjectURL;
            const prevRevokeObj = URL.revokeObjectURL;
            window.MediaSource = class {
                static isTypeSupported() { return true; }
                constructor() { this.readyState = 'open'; }
                addEventListener() {}
            };
            URL.createObjectURL = () => 'blob:fake';
            URL.revokeObjectURL = () => {};
            try {
                localStorage.setItem('litejelly_transport', 'mse');
                const plan = { id: 'mode-test', mode: 'remux', mime: 'video/mp4; codecs="avc1.4d401f, mp4a.40.2"', url: '/media/transcode?id=mode-test', hls_url: '/media/hls/session?id=mode-test', native_seek: false, exact_seek: true, duration: 120 };
                const st = { playback: plan, transport: 'direct', offset: 0, restartAt: null, pendingSeek: null };
                const sess = { active: true, target: 0, next: k => ({ kind: k, cleanups: [] }), cancel: () => {}, current: () => true, once: () => {} };
                const t = window.LiteJelly.createTransport({
                    video: document.createElement('video'), state: st, session: sess, osdBadge: null,
                    displayTime: () => 0, displayDuration: () => 120,
                    resolveLanding: async () => ({ ss: '0', landing: 0, verified: true }),
                    beginPlayback: () => {}, attachSubtitleTracks: () => {},
                    describePipeline: () => '', onRealign: () => {}, showBuffering: () => {}, showToast: () => {}
                });
                await t.load(0, true, false);
                const mseChoice = st.transport;
                localStorage.setItem('litejelly_transport', 'classic');
                await t.load(0, true, false);
                return { mseChoice, classicChoice: st.transport };
            } finally {
                localStorage.removeItem('litejelly_transport');
                window.MediaSource = prevMS;
                URL.createObjectURL = prevCreateObj;
                URL.revokeObjectURL = prevRevokeObj;
            }
        }""")
        self.assertEqual(chosen["mseChoice"], "mse")
        self.assertEqual(chosen["classicChoice"], "classic")
        # Timing & Stats labels match the option label font scale cleanly.
        fonts = self.page.evaluate("""() => ({
            optLabel: getComputedStyle(document.querySelector('#options-menu .opt-label')).fontSize,
            timing: getComputedStyle(document.querySelector('#btn-timing')).fontSize,
            stats: getComputedStyle(document.querySelector('#btn-stats')).fontSize
        })""")
        self.assertEqual(fonts["optLabel"], fonts["timing"])
        self.assertEqual(fonts["timing"], fonts["stats"])

    def test_opensubtitles_search_shows_exact_match_and_fps_mismatch(self):
        self.page.route(
            "**/api/subtitles/search?*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "ok": True,
                    "query": "Fixture",
                    "language": "en",
                    "video_fps": 23.976,
                    "results": [
                        {
                            "file_id": 101,
                            "language": "en",
                            "release": "Show.S01E01.1080p.WEB-DL",
                            "downloads": 500,
                            "hearing_impaired": False,
                            "from_trusted": True,
                            "hash_match": True,
                            "fps": 23.976,
                        },
                        {
                            "file_id": 102,
                            "language": "en",
                            "release": "Show.S01E01.HDTV.25fps",
                            "downloads": 1200,
                            "hearing_impaired": False,
                            "from_trusted": False,
                            "hash_match": False,
                            "fps": 25.0,
                        },
                    ],
                }),
            ),
        )
        self.open_player()
        self.page.click("#btn-subtitles")
        self.page.locator("#subtitle-menu [data-role='search']").click()
        expect(self.page.locator("#search-status")).to_contain_text("1 exact match")
        expect(self.page.locator("#search-status")).to_contain_text("video 23.976 fps")
        expect(self.page.locator(".search-result-badge")).to_have_text("Exact match")
        expect(self.page.locator(".search-result-warn")).to_contain_text("FPS mismatch (video 23.976)")
        # Player OSD/cursor must NOT auto-hide while OpenSubtitles search overlay is open.
        self.page.locator("#player").dispatch_event("mouseleave")
        self.page.wait_for_timeout(200)
        expect(self.page.locator("#osd")).not_to_have_class(re.compile(r"\bhidden\b"))
        expect(self.page.locator("#player")).not_to_have_class(re.compile(r"\bidle\b"))

    def test_vtt_and_srt_reuse_stage_positioning_and_colors(self):
        vtt_body = (
            "WEBVTT\n\n"
            "STYLE\n::cue(.accent) { color: #00ff88; background-color: #112233; }\n\n"
            "00:00.000 --> 05:00.000 line:10% position:30% align:start\n"
            "<c.accent>Positioned</c>\n\n"
            "00:00.000 --> 05:00.000\n"
            "{\\an8}<font color=\"#ffaa00\">Top SRT sign</font>\n\n"
            "00:00.000 --> 05:00.000\n"
            "<c.yellow.bg_blue>Highlighted</c>\n"
        )
        self.playback_subtitles = [
            {"id": "ext:0", "label": "English", "language": "en",
             "kind": "external", "codec": "webvtt", "forced": False, "burn_in_only": False},
        ]
        self.page.route(
            "**/api/subtitle?*",
            lambda route: route.fulfill(
                status=200,
                content_type="text/vtt; charset=utf-8",
                body=vtt_body,
            ),
        )
        self.open_player()
        pos_cue = self.page.locator("#subtitle-stage .subtitle-cue-pos")
        expect(pos_cue).to_contain_text("Positioned", timeout=4000)
        self.assertEqual(pos_cue.evaluate("el => [el.style.left, el.style.top]"), ["30%", "10%"])
        self.assertEqual(pos_cue.locator("span").first.evaluate("el => [el.style.color, el.style.backgroundColor]"),
                         ["rgb(0, 255, 136)", "rgb(17, 34, 51)"])
        top_cue = self.page.locator("#subtitle-stage .subtitle-region.an-8 .subtitle-cue")
        expect(top_cue).to_contain_text("Top SRT sign")
        self.assertEqual(top_cue.locator("span").first.evaluate("el => el.style.color"), "rgb(255, 170, 0)")
        hl_cue = self.page.locator("#subtitle-layer .subtitle-cue span").first
        expect(hl_cue).to_contain_text("Highlighted")
        self.assertEqual(hl_cue.evaluate("el => [el.style.color, el.style.backgroundColor]"),
                         ["rgb(250, 204, 21)", "rgb(96, 165, 250)"])

    def test_switching_extension_server_rebinds_subtitles_and_preserves_off(self):
        from urllib.parse import parse_qs, urlparse

        def make_ext_plan(server_id, label, subs):
            plan = playback_plan({})
            plan.update({
                "id": "ext:demo:ep1", "title": "Demo Ep 1", "is_extension": True,
                "url": ORIGIN + "/media/demo-" + server_id + ".mp4",
                "native_seek": True, "exact_seek": True, "resume": {"position": 0},
                "server": server_id, "server_label": label,
                "servers": [{"id": "srv-a", "label": "Server A"}, {"id": "srv-b", "label": "Server B"}],
                "qualities": [{"id": "Auto", "label": "Auto", "height": 1080}],
                "quality": "Auto", "audio_type": "", "audio_versions": [],
                "subtitles": subs,
            })
            return plan

        plans = {
            "srv-a": make_ext_plan("srv-a", "Server A", [
                {"id": "extsub:0:0", "label": "English", "language": "en",
                 "format": "vtt", "codec": "vtt", "is_ass": False, "burn_in_only": False},
                {"id": "extsub:0:1", "label": "Spanish", "language": "es",
                 "format": "vtt", "codec": "vtt", "is_ass": False, "burn_in_only": False},
            ]),
            "srv-b": make_ext_plan("srv-b", "Server B", [
                {"id": "extsub:1:0", "label": "English", "language": "en",
                 "format": "vtt", "codec": "vtt", "is_ass": False, "burn_in_only": False},
                {"id": "extsub:1:1", "label": "Portuguese", "language": "pt",
                 "format": "vtt", "codec": "vtt", "is_ass": False, "burn_in_only": False},
                {"id": "extsub:1:2", "label": "Spanish", "language": "es",
                 "format": "vtt", "codec": "vtt", "is_ass": False, "burn_in_only": False},
            ]),
        }
        vtt_by_track = {
            "extsub:0:0": "WEBVTT\n\n00:00.000 --> 05:00.000\nServer A English\n",
            "extsub:0:1": "WEBVTT\n\n00:00.000 --> 05:00.000\nServer A Spanish\n",
            "extsub:1:0": "WEBVTT\n\n00:00.000 --> 05:00.000\nServer B English\n",
            "extsub:1:1": "WEBVTT\n\n00:00.000 --> 05:00.000\nServer B Portuguese\n",
            "extsub:1:2": "WEBVTT\n\n00:00.000 --> 05:00.000\nServer B Spanish\n",
        }
        self.page.route("**/api/extensions/preferences*", lambda route: route.fulfill(json={"ok": True}))
        self.page.route(
            "**/api/playback?*",
            lambda route: route.fulfill(
                json=plans.get(parse_qs(urlparse(route.request.url).query).get("server", ["srv-a"])[0], plans["srv-a"])
            ),
        )
        self.page.route(
            "**/api/subtitle?*",
            lambda route: route.fulfill(
                status=200,
                content_type="text/vtt; charset=utf-8",
                body=vtt_by_track[parse_qs(urlparse(route.request.url).query).get("track", [""])[0]],
            ),
        )
        self.page.goto(ORIGIN + "/?watch=ext%3Ademo%3Aep1")
        expect(self.page.locator("#subtitle-layer .subtitle-cue")).to_contain_text("Server A English", timeout=4000)

        # User picks Spanish on Server A (extsub:0:1).
        self.page.locator("#btn-subtitles").dispatch_event("click")
        self.page.locator("#subtitle-menu button[data-track-id='extsub:0:1']").dispatch_event("click")
        expect(self.page.locator("#subtitle-layer .subtitle-cue")).to_contain_text("Server A Spanish", timeout=4000)

        # Switching to Server B re-binds to Spanish on Server B (extsub:1:2) instead of staying blank.
        self.page.locator("#btn-server").dispatch_event("click")
        self.page.locator("#server-menu button[data-server-id='srv-b']").dispatch_event("click")
        expect(self.page.locator("#subtitle-layer .subtitle-cue")).to_contain_text("Server B Spanish", timeout=4000)
        self.assertEqual(self.page.evaluate("window.fixturePlayer.state.activeSubtitle"), "extsub:1:2")

        # Turning subtitles Off and switching back to Server A must keep them Off.
        self.page.locator("#btn-subtitles").dispatch_event("click")
        self.page.locator("#subtitle-menu button[data-track-id='off']").dispatch_event("click")
        self.assertEqual(self.page.evaluate("window.fixturePlayer.state.activeSubtitle"), "off")
        self.page.locator("#btn-server").dispatch_event("click")
        self.page.locator("#server-menu button[data-server-id='srv-a']").dispatch_event("click")
        self.page.wait_for_function("window.fixturePlayer.state.server === 'srv-a'")
        self.assertEqual(self.page.evaluate("window.fixturePlayer.state.activeSubtitle"), "off")

    def test_early_or_failed_end_never_advances_or_marks_finished(self):
        from urllib.parse import parse_qs, urlparse

        ep1 = playback_plan({})
        ep1.update({
            "id": "ext:demo:ep1", "title": "Demo Ep 1", "is_extension": True,
            "url": ORIGIN + "/media/demo-ep1.mp4", "duration": 600,
            "native_seek": True, "exact_seek": True, "resume": {"position": 0},
            "next_id": "ext:demo:ep2", "next_title": "Demo Ep 2",
        })
        ep2 = playback_plan({})
        ep2.update({
            "id": "ext:demo:ep2", "title": "Demo Ep 2", "is_extension": True,
            "url": ORIGIN + "/media/demo-ep2.mp4", "duration": 600,
            "native_seek": True, "exact_seek": True, "resume": {"position": 0},
            "next_id": "",
        })
        playback_calls = []
        progress_calls = []

        def handle_playback(route):
            vid = parse_qs(urlparse(route.request.url).query).get("id", [""])[0]
            playback_calls.append(vid)
            route.fulfill(json=ep2 if vid == "ext:demo:ep2" else ep1)

        def handle_progress(route):
            progress_calls.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(json={"ok": True})

        self.page.route("**/api/playback?*", handle_playback)
        self.page.route("**/api/progress", handle_progress)
        self.page.goto(ORIGIN + "/?watch=ext%3Ademo%3Aep1")
        self.page.wait_for_function("window.fixturePlayer.state.playback && window.fixturePlayer.state.playback.id === 'ext:demo:ep1'")
        playback_calls.clear()
        progress_calls.clear()

        # 1. Failed/zero-duration ended event at t=0 must NOT mark finished or advance.
        self.page.evaluate("""() => {
            window.fixturePlayer.state.playback.duration = 0;
            window.fixtureMedia.time = 0;
            const v = document.getElementById('video-player');
            Object.defineProperty(v, 'duration', { configurable: true, get: () => 0 });
            v.dispatchEvent(new Event('ended'));
        }""")
        expect(self.page.locator("#toast")).to_contain_text("stopped early")
        self.assertEqual(self.page.evaluate("window.fixturePlayer.state.playback.id"), "ext:demo:ep1")
        self.assertEqual(playback_calls, [])
        self.assertFalse(any(p.get("finished") for p in progress_calls))

        # 2. Mid-episode ended event (180s / 600s) must NOT mark finished or advance.
        self.page.evaluate("""() => {
            window.fixturePlayer.state.playback.duration = 600;
            window.fixtureMedia.time = 180;
            const v = document.getElementById('video-player');
            Object.defineProperty(v, 'duration', { configurable: true, get: () => 600 });
            v.dispatchEvent(new Event('ended'));
        }""")
        self.assertEqual(self.page.evaluate("window.fixturePlayer.state.playback.id"), "ext:demo:ep1")
        self.assertEqual(playback_calls, [])
        self.assertFalse(any(p.get("finished") for p in progress_calls))

        # 3. Genuine ended event near end (599s / 600s) with video.error set must NOT advance.
        self.page.evaluate("""() => {
            window.fixtureMedia.time = 599;
            const v = document.getElementById('video-player');
            Object.defineProperty(v, 'error', { configurable: true, get: () => ({ code: 3 }) });
            v.dispatchEvent(new Event('ended'));
        }""")
        self.assertEqual(self.page.evaluate("window.fixturePlayer.state.playback.id"), "ext:demo:ep1")
        self.assertEqual(playback_calls, [])
        self.assertFalse(any(p.get("finished") for p in progress_calls))

        # 4. After playback resumes cleanly and reaches the real end (599s / 600s),
        # it marks finished and advances to ep2.
        self.page.evaluate("""() => {
            const v = document.getElementById('video-player');
            Object.defineProperty(v, 'error', { configurable: true, get: () => null });
            v.dispatchEvent(new Event('playing'));
            window.fixtureMedia.time = 599;
            v.dispatchEvent(new Event('ended'));
        }""")
        self.page.wait_for_function("window.fixturePlayer.state.playback && window.fixturePlayer.state.playback.id === 'ext:demo:ep2'")
        self.assertTrue(any(p.get("id") == "ext:demo:ep1" and p.get("finished") is True for p in progress_calls))

    def test_dialogue_levelling_hidden_for_extensions_and_shown_for_local(self):
        ext_plan = playback_plan({})
        ext_plan.update({
            "id": "ext:demo:ep1", "title": "Demo Ep 1", "is_extension": True,
            "url": ORIGIN + "/media/demo-ep1.mp4", "duration": 600,
            "native_seek": True, "exact_seek": True, "resume": {"position": 0},
        })
        self.page.route("**/api/playback?*", lambda route: route.fulfill(
            json=ext_plan if "ext%3A" in route.request.url or "ext:" in route.request.url else playback_plan({}),
        ))
        self.page.goto(ORIGIN + "/?watch=ext%3Ademo%3Aep1")
        self.page.wait_for_function("window.fixturePlayer.state.playback && window.fixturePlayer.state.playback.id === 'ext:demo:ep1'")
        self.page.locator("#btn-options").dispatch_event("click")
        dialogue_row = self.page.locator("#opt-level").locator("xpath=ancestor::div[contains(@class,'opt-group')][1]")
        transport_row = self.page.locator("#opt-transport").locator("xpath=ancestor::div[contains(@class,'opt-group')][1]")
        expect(dialogue_row).to_have_class(re.compile(r"\bhidden\b"))
        expect(transport_row).to_have_class(re.compile(r"\bhidden\b"))

        # Clicking Boost or Classic pills directly must not restart the extension stream.
        before = self.page.evaluate("window.fixtureMedia.loads.length")
        self.page.locator("#opt-level .opt-pill[data-value='boost']").dispatch_event("click")
        self.page.locator("#opt-transport .opt-pill[data-value='classic']").dispatch_event("click")
        self.assertEqual(self.page.evaluate("window.fixtureMedia.loads.length"), before)

        # Returning to a local film makes Dialogue and Streaming visible again.
        self.open_player()
        self.page.locator("#btn-options").dispatch_event("click")
        expect(dialogue_row).not_to_have_class(re.compile(r"\bhidden\b"))
        expect(transport_row).not_to_have_class(re.compile(r"\bhidden\b"))

    def test_credits_with_post_credit_scene_show_skip_credits_instead_of_up_next(self):
        ep1 = playback_plan({})
        ep1.update({
            "id": "ep-post", "title": "Anime Ep 1", "duration": 1474,
            "native_seek": True, "exact_seek": True, "resume": {"position": 1200},
            "next_id": "ep-next", "next_title": "Anime Ep 2",
            "skip_segments": [
                {"kind": "credits", "start": 1185, "end": 1275, "label": "Skip credits"},
            ],
        })
        self.library_videos = [
            {"id": "ep-post", "title": "Anime Ep 1", "name": "Anime Ep 1",
             "filename": "anime1.mp4", "category": "anime", "extension": "mp4",
             "size": 1024, "modified_ts": 1, "modified": "2026-01-01T00:00:00Z", "genres": []},
            {"id": "ep-next", "title": "Anime Ep 2", "name": "Anime Ep 2",
             "filename": "anime2.mp4", "category": "anime", "extension": "mp4",
             "size": 1024, "modified_ts": 2, "modified": "2026-01-02T00:00:00Z", "genres": []},
        ]
        self.page.route("**/api/playback?*", lambda route: route.fulfill(json=ep1))
        self.page.goto(ORIGIN + "/?watch=ep-post")
        self.page.wait_for_function("window.fixturePlayer.state.playback && window.fixturePlayer.state.playback.id === 'ep-post'")

        # During credits (20:00 = 1200s) with 3m19s of post-credits remaining:
        # show Skip credits and keep Up Next hidden.
        self.page.evaluate("""() => {
            window.fixtureMedia.time = 1200;
            document.getElementById('video-player').dispatchEvent(new Event('timeupdate'));
        }""")
        expect(self.page.locator("#skip-segment")).to_be_visible()
        expect(self.page.locator("#skip-segment")).to_have_text("Skip credits")
        expect(self.page.locator("#up-next")).to_be_hidden()

        # Near the real end (24:10 = 1450s), Up Next appears normally.
        self.page.evaluate("""() => {
            window.fixtureMedia.time = 1450;
            document.getElementById('video-player').dispatchEvent(new Event('timeupdate'));
        }""")
        expect(self.page.locator("#up-next")).to_be_visible()
        expect(self.page.locator("#skip-segment")).to_be_hidden()

        # Without post-credits (credits run to 1474s), Up Next still appears at credits start.
        self.page.evaluate("""() => {
            const p = window.fixturePlayer.state.playback;
            p.skip_segments = [{ kind: 'credits', start: 1380, end: 1474, label: 'Skip credits' }];
            const up = document.getElementById('up-next');
            up.classList.add('hidden');
            up.classList.remove('is-counting');
            window.fixturePlayer.state.upNextDismissed = false;
            window.fixtureMedia.time = 1390;
            document.getElementById('video-player').dispatchEvent(new Event('timeupdate'));
        }""")
        expect(self.page.locator("#up-next")).to_be_visible()
        expect(self.page.locator("#up-next-play")).to_have_class(re.compile(r"\bskip-segment\b"))
        expect(self.page.locator("#up-next")).to_have_class(re.compile(r"\bis-counting\b"))
        expect(self.page.locator("#up-next-play")).to_have_text("Next episode")
        for removed in ("#up-next-heading", "#up-next-sub", "#up-next-cancel", "#up-next-countdown", ".up-next-label"):
            self.assertEqual(self.page.locator(removed).count(), 0)

    def test_large_library_uses_windowed_virtualization(self):
        self.library_videos = [
            {"id": f"m{i}", "title": f"Film {i:04d}", "name": f"Film {i:04d}",
             "filename": f"Film.{i:04d}.mp4", "category": "movies",
             "extension": "mp4", "size": 1024, "modified_ts": 5000 - i,
             "modified": "2026-01-01T00:00:00Z", "genres": ["Action"]}
            for i in range(3000)
        ]
        self.page.goto(ORIGIN + "/")
        self.page.wait_for_selector(".rail-card, #video-grid .card")
        self.page.locator("[data-category='movies']:visible").first.click()
        self.page.wait_for_selector("#video-grid .card")

        top_info = self.page.evaluate("""() => {
            const cards = document.querySelectorAll('#video-grid .card');
            const spacers = document.querySelectorAll('#video-grid .grid-spacer');
            return {
                cards: cards.length,
                spacers: spacers.length,
                bottomH: spacers.length > 1 ? parseFloat(spacers[1].style.height) || 0 : 0,
                firstIdx: cards.length ? Number(cards[0].dataset.vidx || -1) : -1,
            };
        }""")
        self.assertEqual(top_info["spacers"], 2)
        self.assertGreater(top_info["cards"], 0)
        self.assertLess(top_info["cards"], 150)
        self.assertEqual(top_info["firstIdx"], 0)
        self.assertGreater(top_info["bottomH"], 10000)

        # Jump midway down the 3,000-item grid and confirm rows recycle with bounded DOM.
        self.page.evaluate("() => window.scrollTo({ top: 15000, behavior: 'instant' })")
        self.page.wait_for_function("""() => {
            const c = document.querySelector('#video-grid .card');
            return c && Number(c.dataset.vidx || 0) > 100;
        }""")
        mid_info = self.page.evaluate("""() => {
            const cards = document.querySelectorAll('#video-grid .card');
            const spacers = document.querySelectorAll('#video-grid .grid-spacer');
            return {
                cards: cards.length,
                topH: parseFloat(spacers[0].style.height) || 0,
                firstIdx: Number(cards[0].dataset.vidx || -1),
            };
        }""")
        self.assertLess(mid_info["cards"], 180)
        self.assertGreater(mid_info["topH"], 5000)
        self.assertGreater(mid_info["firstIdx"], 100)

        # Searching exits virtual mode cleanly and shows just the matching card.
        self.page.locator("#search-input").fill("Film 0421")
        expect(self.page.locator("#video-grid .card")).to_have_count(1)
        self.assertEqual(self.page.locator("#video-grid .grid-spacer").count(), 0)

    def test_up_next_button_auto_dismisses_after_ten_seconds(self):
        self.page.add_init_script("""(() => {
            const orig = window.setTimeout.bind(window);
            window.__upNextTimers = [];
            window.setTimeout = function (fn, ms, ...args) {
                const id = orig(fn, ms, ...args);
                if (ms === 10000) window.__upNextTimers.push({ id, ms, fn });
                return id;
            };
        })();""")
        ep1 = playback_plan({})
        ep1.update({
            "id": "ep-timer", "title": "Timer Show", "duration": 600,
            "native_seek": True, "exact_seek": True, "resume": {"position": 580},
            "next_id": "ep-timer-2", "next_title": "Timer Show Ep 2",
        })
        self.library_videos = [
            {"id": "ep-timer", "title": "Timer Show", "name": "Timer Show",
             "filename": "t1.mp4", "category": "anime", "extension": "mp4",
             "size": 1024, "modified_ts": 1, "modified": "2026-01-01T00:00:00Z", "genres": []},
            {"id": "ep-timer-2", "title": "Timer Show Ep 2", "name": "Timer Show Ep 2",
             "filename": "t2.mp4", "category": "anime", "extension": "mp4",
             "size": 1024, "modified_ts": 2, "modified": "2026-01-02T00:00:00Z", "genres": []},
        ]
        self.page.route("**/api/playback?*", lambda route: route.fulfill(json=ep1))
        self.page.goto(ORIGIN + "/?watch=ep-timer")
        self.page.wait_for_function("window.fixturePlayer.state.playback && window.fixturePlayer.state.playback.id === 'ep-timer'")
        self.page.evaluate("""() => {
            window.fixtureMedia.time = 580;
            document.getElementById('video-player').dispatchEvent(new Event('timeupdate'));
        }""")
        expect(self.page.locator("#up-next")).to_be_visible()
        expect(self.page.locator("#up-next")).to_have_class(re.compile(r"\bis-counting\b"))
        self.assertEqual(self.page.evaluate("window.__upNextTimers.length"), 1)
        # Fire the scheduled 10s auto-dismiss callback.
        self.page.evaluate("window.__upNextTimers[0].fn()")
        expect(self.page.locator("#up-next")).to_be_hidden()
        self.assertTrue(self.page.evaluate("window.fixturePlayer.state.upNextDismissed"))
        # Subsequent timeupdate must not re-show it during the same episode.
        self.page.evaluate("""() => {
            window.fixtureMedia.time = 585;
            document.getElementById('video-player').dispatchEvent(new Event('timeupdate'));
        }""")
        expect(self.page.locator("#up-next")).to_be_hidden()

    def test_seeking_back_cancels_up_next_and_skip_button_has_timer(self):
        self.page.add_init_script("""(() => {
            const orig = window.setTimeout.bind(window);
            window.__autoTimers = [];
            window.setTimeout = function (fn, ms, ...args) {
                const id = orig(fn, ms, ...args);
                if (ms === 10000) window.__autoTimers.push({ id, ms, fn });
                return id;
            };
        })();""")
        ep1 = playback_plan({})
        ep1.update({
            "id": "ep-seek-cancel", "title": "Seek Show", "duration": 600,
            "native_seek": True, "exact_seek": True, "resume": {"position": 10},
            "next_id": "ep-seek-2", "next_title": "Seek Show Ep 2",
            "skip_segments": [{"kind": "intro", "start": 5, "end": 90, "label": "Skip intro"}],
        })
        self.library_videos = [
            {"id": "ep-seek-cancel", "title": "Seek Show", "name": "Seek Show",
             "filename": "s1.mp4", "category": "anime", "extension": "mp4",
             "size": 1024, "modified_ts": 1, "modified": "2026-01-01T00:00:00Z", "genres": []},
            {"id": "ep-seek-2", "title": "Seek Show Ep 2", "name": "Seek Show Ep 2",
             "filename": "s2.mp4", "category": "anime", "extension": "mp4",
             "size": 1024, "modified_ts": 2, "modified": "2026-01-02T00:00:00Z", "genres": []},
        ]
        self.page.route("**/api/playback?*", lambda route: route.fulfill(json=ep1))
        self.page.goto(ORIGIN + "/?watch=ep-seek-cancel")
        self.page.wait_for_function("window.fixturePlayer.state.playback && window.fixturePlayer.state.playback.id === 'ep-seek-cancel'")

        # Skip Intro uses the shared translucent gray fill timer and auto-dismisses after 10s.
        self.page.evaluate("""() => {
            window.fixtureMedia.time = 10;
            document.getElementById('video-player').dispatchEvent(new Event('timeupdate'));
        }""")
        skip = self.page.locator("#skip-segment")
        expect(skip).to_be_visible()
        expect(skip).to_have_class(re.compile(r"\bis-counting\b"))
        expect(skip).to_have_class(re.compile(r"\bauto-fill-btn\b"))
        expect(self.page.locator("#skip-segment-label")).to_have_text("Skip intro")
        self.page.evaluate("window.__autoTimers[window.__autoTimers.length - 1].fn()")
        expect(skip).to_be_hidden()

        # Enter Up Next window, then seek back before the window -> timer cancelled & button hidden.
        self.page.evaluate("""() => {
            window.fixtureMedia.time = 580;
            document.getElementById('video-player').dispatchEvent(new Event('timeupdate'));
        }""")
        expect(self.page.locator("#up-next")).to_be_visible()
        expect(self.page.locator("#up-next")).to_have_class(re.compile(r"\bis-counting\b"))
        self.page.evaluate("""() => {
            window.fixtureMedia.time = 200;
            document.getElementById('video-player').dispatchEvent(new Event('timeupdate'));
        }""")
        expect(self.page.locator("#up-next")).to_be_hidden()
        expect(self.page.locator("#up-next")).not_to_have_class(re.compile(r"\bis-counting\b"))
        self.assertIsNone(self.page.evaluate("window.fixturePlayer.state.upNextTimer"))

    def test_extension_auto_server_fallback_tries_next_once_and_stops(self):
        from urllib.parse import parse_qs, urlparse

        def make_plan(srv, label):
            plan = playback_plan({})
            plan.update({
                "id": "ext:demo:fb1", "title": "Fallback Ep 1", "is_extension": True,
                "url": ORIGIN + "/media/" + srv + ".mp4", "duration": 600,
                "native_seek": True, "exact_seek": True, "resume": {"position": 0},
                "server": srv, "server_label": label,
                "servers": [{"id": "srv-a", "label": "Server A"}, {"id": "srv-b", "label": "Server B"}],
            })
            return plan

        requested = []

        def handle_playback(route):
            srv = parse_qs(urlparse(route.request.url).query).get("server", ["srv-a"])[0]
            requested.append(srv)
            route.fulfill(json=make_plan(srv, "Server B" if srv == "srv-b" else "Server A"))

        self.page.route("**/api/playback?*", handle_playback)
        self.page.goto(ORIGIN + "/?watch=ext%3Ademo%3Afb1")
        self.page.wait_for_function("window.fixturePlayer.state.playback && window.fixturePlayer.state.playback.server === 'srv-a'")
        requested.clear()

        # Unknown-duration ended event on Server A auto-switches to Server B.
        self.page.evaluate("""() => {
            window.fixturePlayer.state.playback.duration = 0;
            window.fixtureMedia.time = 0;
            const v = document.getElementById('video-player');
            Object.defineProperty(v, 'duration', { configurable: true, get: () => 0 });
            v.dispatchEvent(new Event('ended'));
        }""")
        expect(self.page.locator("#toast")).to_contain_text("Server B")
        self.page.wait_for_function("window.fixturePlayer.state.playback && window.fixturePlayer.state.playback.server === 'srv-b'")
        self.assertEqual(requested, ["srv-b"])

        # Failing on Server B as well must NOT loop back to Server A.
        self.page.evaluate("""() => {
            window.fixturePlayer.state.playback.duration = 0;
            window.fixtureMedia.time = 0;
            const v = document.getElementById('video-player');
            Object.defineProperty(v, 'duration', { configurable: true, get: () => 0 });
            v.dispatchEvent(new Event('ended'));
        }""")
        expect(self.page.locator("#toast")).to_contain_text("stopped early")
        self.assertEqual(requested, ["srv-b"])


if __name__ == "__main__":
    unittest.main()
