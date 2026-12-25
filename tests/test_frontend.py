"""Checks on the browser code, which no other test touches.

There is no build step and no runtime here, so nothing catches a renamed
element or a method the target browser does not have until it fails on the
television. A call to a function that does not exist once reached production
this way, and so did a lookup for an id that had been renamed.

These are deliberately blunt textual checks. They cannot prove the code
works; they only catch the mistakes that have actually happened, and the
ones the browser floor makes easy.

Run with:  python -m unittest discover -s tests
"""

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

STATIC = Path(__file__).resolve().parent.parent / "static"


# A slash begins a regex where a value cannot already have ended, so these are
# what may appear just before one. After a name, a number or a closing bracket
# it is division instead.
_REGEX_PRECEDERS = set("(,=:[!&|?{};+-*%^~<>")
_REGEX_KEYWORDS = {
    "return", "typeof", "case", "in", "of", "new", "delete", "void",
    "instanceof", "do", "else", "yield", "await",
}


def _starts_regex(last: str, last_word: str) -> bool:
    if not last:
        return True
    if last_word in _REGEX_KEYWORDS:
        return True
    return last in _REGEX_PRECEDERS


def strip_js(source: str) -> str:
    """Remove comments, strings and regex literals.

    Everything here scans for code, and a word inside a message is not code.
    Regex literals have to be recognised properly rather than skipped: a
    character class holding a quote used to be read as the start of a string,
    which swallowed the rest of the file and hid every function in it.
    """
    out = []
    i = 0
    n = len(source)
    last = ""        # last significant character kept
    last_word = ""   # identifier immediately before it, for keyword checks
    while i < n:
        char = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if char == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                i += 1
        elif char == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                i += 1
            i += 2
        elif char in "\"'`":
            quote = char
            i += 1
            while i < n and source[i] != quote:
                if source[i] == "\\":
                    i += 1
                i += 1
            i += 1
            out.append('""')
            last, last_word = '"', ""
        elif char == "/" and _starts_regex(last, last_word):
            i += 1
            in_class = False
            while i < n:
                current = source[i]
                if current == "\\":
                    i += 2
                    continue
                if current == "\n":
                    break
                if current == "[":
                    in_class = True
                elif current == "]":
                    in_class = False
                elif current == "/" and not in_class:
                    break
                i += 1
            i += 1
            while i < n and source[i].isalpha():
                i += 1
            out.append("0")
            last, last_word = "0", ""
        else:
            out.append(char)
            if not char.isspace():
                last = char
                last_word = last_word + char if (char.isalnum() or char in "_$") else ""
            i += 1
    return "".join(out)


def read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


# Names the browser provides. Anything called but not defined and not here is
# either a typo or a function that was deleted from under its callers.
BROWSER_GLOBALS = {
    "Array", "Boolean", "Date", "Error", "Infinity", "Intl", "JSON", "Map",
    "Math", "NaN", "Number", "Object", "Promise", "RegExp", "Set", "String",
    "Symbol", "WeakMap", "clearInterval", "clearTimeout", "confirm", "decodeURI",
    "decodeURIComponent", "encodeURI", "encodeURIComponent", "fetch",
    "isFinite", "isNaN", "parseFloat", "parseInt", "requestAnimationFrame",
    "cancelAnimationFrame", "setInterval", "setTimeout", "alert",
    "IntersectionObserver", "MutationObserver", "AbortController", "Image",
    "MediaSource",
    "URLSearchParams", "FormData", "Headers", "Request", "Response", "Blob",
    "FileReader", "TextDecoder", "TextEncoder", "CustomEvent", "Event",
    "Uint8Array", "btoa", "atob",
    "document", "window", "navigator", "location", "history", "localStorage",
    "console", "performance", "screen", "matchMedia", "getComputedStyle",
    "if", "for", "while", "switch", "catch", "return", "typeof", "function",
    "new", "else", "do", "await", "in", "of", "case", "delete", "void", "yield",
    "super", "this", "instanceof", "async",
}


class ScriptSanityTests(unittest.TestCase):
    """Every function that is called has to exist."""

    def _check(self, filename):
        code = strip_js(read(filename))

        defined = set(re.findall(r"function\s+([A-Za-z_$][\w$]*)", code))
        defined |= set(re.findall(
            r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=", code))
        defined |= set(re.findall(r"\b([A-Za-z_$][\w$]*)\s*=>", code))
        for parameters in re.findall(r"\bfunction(?:\s+[\w$]+)?\s*\(([^)]*)\)", code):
            defined.update(part.strip() for part in parameters.split(",") if part.strip())
        # Destructured and parameter names, which are also callable.
        defined |= set(re.findall(r"(?:const|let|var)\s*{([^}]*)}", code and
                                  " ".join(re.findall(
                                      r"(?:const|let|var)\s*{([^}]*)}", code))))
        for group in re.findall(r"(?:const|let|var)\s*{([^}]*)}", code):
            defined |= {part.strip().split(":")[-1].strip()
                        for part in group.split(",") if part.strip()}

        missing = set()
        for name in re.findall(r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*\(", code):
            if name in defined or name in BROWSER_GLOBALS:
                continue
            missing.add(name)

        self.assertEqual(missing, set(),
                         f"{filename} calls names that are never defined")

    def test_app_js_calls_resolve(self):
        self._check("app.js")

    def test_transport_js_calls_resolve(self):
        self._check("transport.js")

    def test_player_menus_js_calls_resolve(self):
        self._check("player-menus.js")

    def test_subtitles_js_calls_resolve(self):
        self._check("subtitles.js")

    def test_library_view_js_calls_resolve(self):
        self._check("library-view.js")

    def test_player_stats_js_calls_resolve(self):
        self._check("player-stats.js")

    def test_identify_js_calls_resolve(self):
        self._check("identify.js")

    def test_admin_js_calls_resolve(self):
        self._check("admin.js")

    def test_player_session_calls_resolve(self):
        self._check("player-session.js")

    def test_litejelly_namespace_contracts(self):
        """Every window.LiteJelly.<member> used in app.js must be exported by an earlier script."""
        html = read("index.html")
        scripts = re.findall(r'src="/static/([^"]+\.js)"', html)
        self.assertIn("app.js", scripts)
        earlier = scripts[:scripts.index("app.js")]
        # Lazy-loaded on demand by app.js (extension streams, Home rails, stats overlay).
        exported = set()
        for name in earlier + ["ext-controls.js", "ext-home.js", "player-stats.js", "identify.js"]:
            code = strip_js_keep_strings(read(name))
            exported.update(re.findall(r"window\.LiteJelly\.([A-Za-z_$][\w$]*)\s*=", code))
        app_code = strip_js_keep_strings(read("app.js"))
        used = set(re.findall(r"window\.LiteJelly\.([A-Za-z_$][\w$]*)\s*\(", app_code))
        missing = sorted(used - exported)
        self.assertEqual(missing, [], f"app.js calls missing LiteJelly exports: {missing}")


class ElementIdTests(unittest.TestCase):
    """Ids looked up in script have to exist in the markup.

    Renaming a control and missing one lookup leaves a null that only fails
    when that feature is used.
    """

    def _ids_in(self, html_name):
        html = read(html_name)
        return set(re.findall(r'\bid="([^"]+)"', html))

    def _check(self, js_name, html_name):
        code = strip_js_keep_strings(read(js_name))
        wanted = set(re.findall(r"""\$\(\s*['"]#([A-Za-z][\w-]*)['"]""", code))
        wanted |= set(re.findall(
            r"""getElementById\(\s*['"]([A-Za-z][\w-]*)['"]""", code))
        present = self._ids_in(html_name)
        self.assertEqual(sorted(wanted - present), [],
                         f"{js_name} looks up ids that {html_name} does not define")

    def test_app_ids_exist(self):
        self._check("app.js", "index.html")

    def test_admin_ids_exist(self):
        self._check("admin.js", "admin.html")


class TrackPreferenceTests(unittest.TestCase):
    """Audio and subtitle choices are scoped to one show.

    They were a single global setting, so turning subtitles off for a film
    left them off for the whole library with nothing on screen saying so.
    """

    def test_choices_are_stored_per_series(self):
        code = strip_js_keep_strings(read("app.js")) + strip_js_keep_strings(read("subtitles.js"))
        self.assertIn("TRACK_PREF_KEY", code)
        self.assertIn("series_id", code)
        for gone in ("'litejelly_subtitle'", "'litejelly_audio_lang'"):
            self.assertNotIn(gone, code,
                             "track choices must not be stored globally again")

    def test_both_menus_offer_a_reset(self):
        code = strip_js_keep_strings(read("app.js")) + strip_js_keep_strings(read("subtitles.js"))
        self.assertIn("resetSubtitlePref", code)
        self.assertIn("resetAudioPref", code)
        self.assertEqual(code.count("appendPrefNote(menu, pref"), 2,
                         "each track menu has to say what is remembered")


class PopupItemLabelTests(unittest.TestCase):
    """Measured: $('span', button) matched the *label* span, so pressing Speed
    relabelled the row "1.25x" and the word "Speed" was gone until reload.
    Popup rows all start with a label span, so the value must be addressed by
    its own class."""

    def test_popup_rows_are_updated_by_hint_class(self):
        code = strip_js_keep_strings(read("app.js"))
        buttons = re.findall(r"""\$\(\s*['"]span['"]\s*,\s*el\.(\w+)\)""", code)
        markup = read("index.html")
        offenders = []
        for name in set(buttons):
            slug = re.sub(r"(?<!^)(?=[A-Z])", "-", name).lower()
            row = re.search(r'<button id="%s".*?</button>' % re.escape(slug),
                            markup, re.S)
            if row and "popup-item-label" in row.group(0):
                offenders.append(slug)
        self.assertEqual(offenders, [],
                         "popup rows must target .popup-item-hint span")


class StripJsTests(unittest.TestCase):
    """The scanner every other check is built on.

    Measured: a regex whose character class held a quote was read as the start
    of a string, which swallowed the rest of the file, so three real functions
    were reported as never defined.
    """

    def test_a_quote_inside_a_regex_is_not_a_string(self):
        code = strip_js("""var re = /['"]+/g;\nfunction alive() {}""")
        self.assertIn("function alive", code)

    def test_a_slash_inside_a_character_class_is_not_the_end(self):
        code = strip_js("""var re = /[/]/g;\nfunction alive() {}""")
        self.assertIn("function alive", code)

    def test_division_is_not_a_regex(self):
        code = strip_js("var half = total / 2; var rest = (a + b) / c; keep();")
        self.assertIn("keep()", code)
        self.assertIn("/", code)

    def test_a_regex_after_a_keyword_is_recognised(self):
        code = strip_js("function f() { return /a{2}/.test(x); }\nfunction alive() {}")
        self.assertIn("function alive", code)

    def test_strings_lose_their_contents(self):
        code = strip_js("var s = 'function ghost() {}';")
        self.assertNotIn("ghost", code)

    def test_comments_are_dropped(self):
        self.assertNotIn("ghost", strip_js("// function ghost() {}\nreal();"))
        self.assertNotIn("ghost", strip_js("/* function ghost() {} */ real();"))

    def test_regex_brackets_do_not_unbalance_the_source(self):
        code = strip_js("var re = /[{(]/g; function alive() {}")
        self.assertEqual(code.count("{"), code.count("}"))
        self.assertEqual(code.count("("), code.count(")"))


class BracketBalanceTests(unittest.TestCase):
    """A stray brace is a blank page, and nothing else here notices.

    Measured: an extra } left in admin.js killed the whole settings page while
    every other check still passed, because they only look at names.
    """

    PAIRS = {"{": "}", "(": ")", "[": "]"}

    def _check(self, filename):
        code = strip_js(read(filename))
        stack = []
        line = 1
        for char in code:
            if char == "\n":
                line += 1
            elif char in self.PAIRS:
                stack.append((char, line))
            elif char in self.PAIRS.values():
                self.assertTrue(stack, f"{filename}: unmatched {char} on line {line}")
                opened, opened_line = stack.pop()
                self.assertEqual(
                    self.PAIRS[opened], char,
                    f"{filename}: {opened} on line {opened_line} closed by {char} "
                    f"on line {line}")
        self.assertEqual(stack, [], f"{filename}: never closed {stack}")

    def test_app_js_is_balanced(self):
        self._check("app.js")

    def test_transport_js_is_balanced(self):
        self._check("transport.js")

    def test_player_menus_js_is_balanced(self):
        self._check("player-menus.js")

    def test_subtitles_js_is_balanced(self):
        self._check("subtitles.js")

    def test_library_view_js_is_balanced(self):
        self._check("library-view.js")

    def test_player_stats_js_is_balanced(self):
        self._check("player-stats.js")

    def test_admin_js_is_balanced(self):
        self._check("admin.js")


class RailScrollTests(unittest.TestCase):
    """A hidden scrollbar has to come with another way to scroll.

    Measured: the native bar ate 10px of every rail, and a wheel over a rail
    scrolled the page instead, so dragging that bar was the only way a mouse
    could reach the rest of a row.
    """

    def test_rails_hide_the_bar_and_take_the_wheel(self):
        rail = re.search(r"\.rail\s*\{[^}]*\}", read("style.css"))
        self.assertIsNotNone(rail, "the .rail rule went missing")
        self.assertIn("scrollbar-width: none", rail.group(0))
        code = strip_js_keep_strings(read("app.js"))
        self.assertIn("onRailWheel", code)
        # preventDefault is ignored on a passive listener.
        self.assertIn("passive: false", code)


class ClassReuseTests(unittest.TestCase):
    """A class belongs to one widget.

    Measured: a new Options row was given the existing .transport-btn class,
    which styles the round rewind/play buttons, so the row rendered as a 64px
    circle inside a list of full-width rows.
    """

    SHARED = {"hidden", "adjusted", "unavailable", "active"}

    def _classes_by_element(self, html):
        for match in re.finditer(r'class="([^"]+)"', html):
            yield set(match.group(1).split())

    def test_popup_rows_do_not_borrow_another_widgets_class(self):
        html = read("index.html")
        popup, other = set(), set()
        for classes in self._classes_by_element(html):
            (popup if "popup-item" in classes else other).update(classes)
        popup -= {"popup-item"} | self.SHARED
        clash = sorted(popup & other)
        self.assertEqual(clash, [],
                         "these classes style a different control as well")


def strip_js_keep_strings(source: str) -> str:
    """Drop comments only. Selectors live inside strings."""
    out = []
    i = 0
    n = len(source)
    while i < n:
        char = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if char == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                i += 1
        elif char == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(char)
            i += 1
    return "".join(out)


def _supports_ranges(css: str):
    """Character spans covered by an @supports block, by matching braces.

    Splitting on the first block only checked the top of the file, which let
    a rule appended to the end through unnoticed.
    """
    spans = []
    for match in re.finditer(r"@supports[^{]*\{", css):
        depth = 1
        i = match.end()
        while i < len(css) and depth:
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
            i += 1
        spans.append((match.start(), i))
    return spans


class BrowserFloorTests(unittest.TestCase):
    """The television runs a browser from 2016.

    Anything newer has to be behind a feature query or a fallback, because it
    fails silently there and works everywhere we develop.
    """

    def test_no_modern_javascript_syntax(self):
        code = "".join(strip_js(read(name)) for name in (
            "app.js", "admin.js", "player-session.js", "transport.js",
            "hls-player.js", "player-menus.js", "subtitles.js", "library-view.js",
            "player-stats.js", "ext-controls.js", "ext-home.js", "identify.js", "tracker-sheet.js"
        ))
        self.assertNotIn("?.", code, "optional chaining needs Chrome 80")
        self.assertNotIn("??", code, "nullish coalescing needs Chrome 80")
        self.assertNotRegex(code, r"\.flatMap\(", "flatMap needs Chrome 69")
        self.assertNotRegex(code, r"Object\.fromEntries",
                            "Object.fromEntries needs Chrome 73")
        self.assertNotRegex(code, r"\.at\(", "Array.at needs Chrome 92")

    def test_replace_children_has_a_fallback(self):
        """replaceChildren is Chrome 86 and used throughout, so the polyfill
        has to be present or the whole interface renders nothing."""
        code = read("app.js")
        self.assertIn("replaceChildren", code)
        self.assertRegex(
            code, r"replaceChildren\s*(?:=|\]\s*=)|prototype\.replaceChildren",
            "replaceChildren is used but never polyfilled")

    def test_modern_css_is_behind_a_feature_query(self):
        """Each of these silently does nothing on the floor browser."""
        css = read("style.css")
        guarded = _supports_ranges(css)
        for prop in ("aspect-ratio:", "content-visibility:", "inset:"):
            for match in re.finditer(re.escape(prop), css):
                where = match.start()
                self.assertTrue(
                    any(start <= where < end for start, end in guarded),
                    f"{prop} at offset {where} is not inside an @supports block")

    def test_flex_gap_has_a_margin_fallback(self):
        """gap in flexbox is Chrome 84. Where it is used there must also be a
        sibling-margin rule, or rows collapse together."""
        css = read("style.css")
        if re.search(r"^\s*gap:", css, re.MULTILINE):
            self.assertRegex(css, r"\>\s*\*\s*\+\s*\*",
                             "flex gap is used with no margin fallback")


class NoRemoteAssetTests(unittest.TestCase):
    """Nothing may be fetched from the internet.

    The server is meant to work on a phone with no connection, and the policy
    blocks outside script anyway.
    """

    def test_markup_has_no_external_references(self):
        for name in ("index.html", "admin.html"):
            html = read(name)
            for attr in re.findall(r'(?:src|href)="([^"]+)"', html):
                self.assertFalse(
                    attr.startswith(("http://", "https://", "//")),
                    f"{name} loads {attr} from the network")

    def test_stylesheets_have_no_external_references(self):
        for name in ("style.css", "admin.css"):
            css = read(name)
            for url in re.findall(r"url\(\s*['\"]?([^)'\"]+)", css):
                self.assertFalse(
                    url.startswith(("http://", "https://", "//")),
                    f"{name} loads {url} from the network")

    def test_fonts_are_bundled(self):
        css = read("style.css")
        for url in re.findall(r"url\(\s*['\"]?([^)'\"]+)", css):
            if not url.startswith("data:"):
                target = (STATIC / url.lstrip("/").replace("static/", "")).resolve()
                self.assertTrue(target.exists(), f"missing font file {url}")


class TransportSyncAndStatsTests(unittest.TestCase):
    """Reconnect & sync fixes plus real observed values in the stats overlay."""

    def test_transport_has_no_stray_initial_metric_resets(self):
        code = strip_js(read("transport.js"))
        self.assertEqual(code.count("if (initial) resetMetrics()"), 1,
                         "if (initial) resetMetrics() belongs only inside load()")

    def test_transport_verifies_landings_and_stamps_fmp4_video_start(self):
        transport = read("transport.js")
        app = read("app.js")
        self.assertIn("parseMp4Offsets", transport)
        self.assertIn("resolveVerifiedLanding", transport)
        self.assertIn("waitUntilResumable", transport)
        self.assertIn("point.landing - videoStart", transport)
        self.assertIn("verified", app)

    def test_player_stats_shows_observed_metrics_not_mirrored_seeks(self):
        stats = read("player-stats.js")
        self.assertIn("videoStartPts", stats)
        self.assertIn("audioStartPts", stats)
        self.assertIn("avDeltaMs", stats)
        self.assertIn("appliedOffset", stats)
        self.assertIn("currentCue", stats)
        self.assertNotIn("' · seek ' + formatPreciseClock(nowSec", stats)


class SeriesNavigationTests(unittest.TestCase):
    """Series & anime views must stay escapable via topbar tabs, brand, and Back."""

    def test_category_navigation_closes_active_series_and_strips_series_param(self):
        lib_view = read("library-view.js")
        fn = re.search(r"function selectCategory\(key\)\s*\{[^}]+\}", lib_view)
        self.assertIsNotNone(fn)
        self.assertIn("closeSeries(true)", fn.group(0))
        self.assertIn("!state.seriesId", lib_view)

    def test_single_series_back_shows_immediately_without_duplicate_buttons(self):
        html = read("index.html")
        lib_view = read("library-view.js")
        app = read("app.js")
        self.assertIn('id="brand-home"', html)
        self.assertIn('id="series-back"', html)
        self.assertNotIn('id="topbar-back"', html)
        self.assertNotIn('id="series-home"', html)
        self.assertIn("el.seriesHero.classList.remove('hidden')", lib_view)
        self.assertIn("el.brandHome.addEventListener", app)


class UiAccessibilityAndPolishTests(unittest.TestCase):
    """Focus trapping, phone touch targets, live region announcements, and search badge."""

    def test_modals_and_menus_trap_and_restore_focus(self):
        app = read("app.js") + read("identify.js")
        menus = read("player-menus.js")
        subs = read("subtitles.js")
        for target in (
            "trapFocus(el.authGate, event)",
            "userMenuOpen()",
            "openUserMenu(",
            "closeUserMenu(",
            "trapFocus(el.themeModal, event)",
            "trapFocus(el.viewerPicker, event)",
            "trapFocus(el.identifyModal, event)",
            "trapFocus(el.searchPanel, event)",
            "trapFocus(activeMenu, event)",
            "restoreElementFocus(target, el.accountBtn)",
            "restoreElementFocus(target, el.viewerBtn)",
        ):
            self.assertIn(target, app)
        self.assertIn("activeMenu: activeMenu", menus)
        self.assertIn("searchReturnFocus", subs)

    def test_phone_touch_targets_meet_48px_minimum(self):
        css = read("style.css")
        self.assertIn("min-width: 48px; min-height: 48px;", css)
        phone_rule = re.search(
            r'\[data-profile="phone"\]\s+\.nav-link[^}]*min-width:\s*48px;\s*min-height:\s*48px;',
            css,
        )
        self.assertIsNotNone(phone_rule)
        for selector in (".icon-btn", ".chip", ".hero-play", ".identify-btn", ".popup-item", ".user-menu-item"):
            self.assertIn(f'[data-profile="phone"] {selector}', phone_rule.group(0))
        self.assertIn('[data-profile="phone"] .theme-swatch', css)

    def test_live_region_announcer_and_search_feedback_exist(self):
        html = read("index.html")
        css = read("style.css")
        app = read("app.js")
        lib_view = read("library-view.js")
        self.assertIn('id="sr-announcer"', html)
        self.assertIn('aria-live="polite"', html)
        self.assertIn('id="search-badge"', html)
        self.assertIn(".search-badge", css)
        self.assertIn("function announce(message)", app)
        self.assertIn("announce('Subtitle timing '", app)
        self.assertIn("announce('Audio timing '", app)
        self.assertIn("announce('Switching quality to '", app)
        self.assertIn("announce('Library rescan complete: '", app)
        self.assertIn("announce('Library updated: '", app)
        self.assertIn("announce('Showing ' + n", lib_view)
        self.assertIn("searchBadge", lib_view)

    def test_subtitle_realign_and_stall_hooks_are_wired(self):
        subs = read("subtitles.js")
        transport = read("transport.js")
        app = read("app.js")
        self.assertIn("function realign(currentTime)", subs)
        self.assertIn("realign: realign", subs)
        self.assertIn("addEventListener('playing', onMediaRealign)", subs)
        self.assertIn("function markStall()", transport)
        self.assertIn("function onPlaying()", transport)
        self.assertIn("if (deps.onRealign) deps.onRealign()", transport)
        self.assertIn("transport.markStall()", app)
        self.assertIn("transport.onPlaying()", app)
        self.assertIn("subtitles.realign", app)

    def test_trackers_modal_and_item_triggers_exist(self):
        html = read("index.html")
        user_html = read("user.html")
        user_js = read("user.js")
        app = read("app.js")
        lib_view = read("library-view.js")
        sheet = read("tracker-sheet.js")
        for el_id in ("series-tracker-btn", "series-more-btn"):
            self.assertIn(f'id="{el_id}"', html)
        # The tracker sheet is lazy: no modal markup in the TV bundle, loaded on first use.
        self.assertNotIn('id="trackers-modal"', html)
        self.assertIn("/static/tracker-sheet.js", app)
        self.assertIn("/static/tracker-sheet.js", read("extensions.js"))
        self.assertIn('/user#trackers', sheet)
        self.assertIn("/api/trackers/sheet", sheet)
        self.assertIn("el.seriesTrackerBtn", lib_view)
        self.assertNotIn("auth-trackers-btn", html)
        for el_id in ("trakt-device-box", "anilist-token-form", "tracker-accounts-list"):
            self.assertNotIn(f'id="{el_id}"', html)
            self.assertIn(f'id="{el_id}"', user_html)
        self.assertIn("/api/trackers", user_js)

    def test_user_dropdown_menu_and_user_page(self):
        html = read("index.html")
        app = read("app.js")
        user_html = read("user.html")
        user_js = read("user.js")
        # Legacy topbar clutter is removed; player fullscreen stays inside #player.
        for removed_id in ("fullscreen-btn", "theme-btn", "settings-link", "account-modal"):
            self.assertNotIn(f'id="{removed_id}"', html)
        # Topbar right order: search -> rescan -> viewer switcher -> user dropdown.
        order_topbar = ["search-box", "rescan-btn", "viewer-btn", "user-menu-wrap"]
        positions = [html.index(f'id="{x}"') for x in order_topbar]
        self.assertEqual(positions, sorted(positions))
        # Dropdown item order: Themes, User settings, Admin panel, Switch user, Sign out.
        menu_order = ["menu-theme", "menu-user-settings", "menu-admin", "menu-switch-user", "menu-logout"]
        menu_positions = [html.index(f'id="{x}"') for x in menu_order]
        self.assertEqual(menu_positions, sorted(menu_positions))
        self.assertIn('href="/user"', html)
        self.assertIn('href="/admin"', html)
        self.assertIn("renderUserMenuButton", app)
        for el_id in ("profile-form", "password-form", "surface-group", "seed-group", "qc-approve-form"):
            self.assertIn(f'id="{el_id}"', user_html)
        for endpoint in ("/api/auth/profile", "/api/auth/password", "/api/auth/preferences", "/api/auth/quick-connect/approve"):
            self.assertIn(endpoint, user_js)

    def test_batch1_ui_polish_rules(self):
        css = read("style.css")
        admin_css = read("admin.css")
        subs = read("subtitles.js")
        lib_view = read("library-view.js")
        self.assertIn("#player:not(.hidden) ~ #toast", css)
        self.assertIn('[data-profile="phone"] .brand', css)
        self.assertIn('[data-profile="phone"] .osd-controls-row{flex-wrap:nowrap;overflow-x:auto', css)
        self.assertIn('[data-profile="phone"] .progress-wrap{height:36px;}', css)
        self.assertIn('[data-profile="tv"] .viewer-btn,[data-profile="tv"] .account-chip', css)
        self.assertIn('[data-profile="tv"] .user-menu-admin', css)
        self.assertIn("white-space:nowrap", css)
        self.assertIn(".account-panel{max-width:540px;}", css)
        self.assertIn("Set up in Admin", subs)
        self.assertIn("code + ' \\u00b7 ' + timeText", lib_view)
        self.assertIn("backdrop-filter: blur(12px);", admin_css)

    def test_hls_controls_and_lazy_loader(self):
        admin_html = read("admin.html")
        admin_js = read("admin.js")
        index_html = read("index.html")
        transport = read("transport.js")
        hls_player = read("hls-player.js")
        stats = read("player-stats.js")
        for el_id in ("hls_enabled", "hls_max_cache_mb", "hls-clear", "hls-cache-usage"):
            self.assertIn(f'id="{el_id}"', admin_html)
        self.assertIn("/api/admin/hls/clear", admin_js)
        self.assertIn("hls_max_cache_mb", admin_js)
        # Lazy-loaded outside index.html so `/` payload stays within budget.
        self.assertNotIn("hls.min.js", index_html)
        self.assertNotIn("hls-player.js", index_html)
        self.assertIn("/static/hls-player.js", transport)
        # The full build: the light one has no alternate-audio renditions, so
        # streams that carry audio as separate EXT-X-MEDIA tracks play silent.
        self.assertIn("/static/vendor/hls.min.js", hls_player)
        self.assertIn("HLS buffered", stats)
        self.assertTrue((STATIC / "vendor" / "hls.min.js").is_file())

    def test_fullscreen_button_swaps_enter_and_exit_icons(self):
        index_html = read("index.html")
        app_js = read("app.js")
        self.assertIn('id="player-fs-btn"', index_html)
        self.assertIn('class="fs-icon-enter"', index_html)
        self.assertIn('class="fs-icon-exit hidden"', index_html)
        self.assertIn("btn.setAttribute('aria-pressed', String(isFull))", app_js)

    def test_next_episode_plan_preload_hooks(self):
        app_js = read("app.js")
        self.assertIn("function preloadNextPlan(nextId)", app_js)
        self.assertIn("takePreloadedPlan(videoId, planUrl)", app_js)
        self.assertIn("preloadNextPlan(plan.next_id)", app_js)
        self.assertIn("clearPreloadedPlan();", app_js)

    def test_fetch_calls_include_same_origin_credentials(self):
        # Chrome < 68 defaults fetch() to credentials: 'omit', breaking Quick Connect cookies.
        for name in ("app.js", "transport.js", "hls-player.js", "subtitles.js"):
            src = read(name)
            for match in re.finditer(r"(?<!\.)\bfetch\s*\(", src):
                window = src[match.start():match.start() + 260]
                self.assertIn("credentials: 'same-origin'", window, f"{name}: {window[:80]}")


if __name__ == "__main__":
    unittest.main()
