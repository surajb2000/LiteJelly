"""Playwright E2E test for LiteJelly /books hub, CBZ reader modes, progress, and mobile layout."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest
import zipfile

from playwright.sync_api import expect, sync_playwright

from litejelly.auth import hash_password
from litejelly.config import Config, MediaDir
from litejelly.web import Application, create_server

ROOT = Path(__file__).resolve().parents[2]

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_multipage_pdf(num_pages: int = 20, width: int = 612, height: int = 792) -> bytes:
    """Build a minimal valid multi-page PDF using stdlib bytes only."""
    objs: list[bytes] = []
    # 1: Catalog, 2: Pages, 3: Font
    kids = " ".join(f"{4 + i * 2} 0 R" for i in range(num_pages))
    objs.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objs.append(f"2 0 obj\n<< /Type /Pages /Kids [ {kids} ] /Count {num_pages} >>\nendobj\n".encode("ascii"))
    objs.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")
    for i in range(num_pages):
        page_id = 4 + i * 2
        content_id = page_id + 1
        stream = f"BT /F1 36 Tf 72 {height - 120} Td (Page {i + 1}) Tj ET\n".encode("ascii")
        objs.append(
            f"{page_id} 0 obj\n<< /Type /Page /Parent 2 0 R "
            f"/MediaBox [0 0 {width} {height}] "
            f"/Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {content_id} 0 R >>\nendobj\n".encode("ascii")
        )
        objs.append(
            f"{content_id} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"endstream\nendobj\n"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


class BooksBrowserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        cbz_path = root / "comics" / "Star Manga" / "Star Manga Ch 01.cbz"
        cbz_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(cbz_path, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("01.png", _TINY_PNG)
            zf.writestr("02.png", _TINY_PNG)
            zf.writestr("03.png", _TINY_PNG)
            zf.writestr(
                "ComicInfo.xml",
                (
                    "<ComicInfo>"
                    "<Title>Starlight Pilot</Title>"
                    "<Series>Star Manga</Series>"
                    "<Number>1</Number>"
                    "<Manga>Yes</Manga>"
                    "</ComicInfo>"
                ).encode("utf-8"),
            )
        cbz2_path = root / "comics" / "Star Manga" / "Star Manga Ch 02.cbz"
        with zipfile.ZipFile(cbz2_path, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("01.png", _TINY_PNG)
            zf.writestr(
                "ComicInfo.xml",
                (
                    "<ComicInfo>"
                    "<Title>Starlight Next</Title>"
                    "<Series>Star Manga</Series>"
                    "<Number>2</Number>"
                    "<Manga>Yes</Manga>"
                    "</ComicInfo>"
                ).encode("utf-8"),
            )
        epub_path = root / "comics" / "Novels" / "Orbit.epub"
        epub_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(epub_path, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("mimetype", "application/epub+zip")
            zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
            zf.writestr("content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Orbit Story</dc:title></metadata><manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine></package>')
            zf.writestr("ch1.xhtml", "<html><body><h1>Arrival</h1><p>Hello from Orbit.</p></body></html>")
        pdf_path = root / "comics" / "Docs" / "BigDoc.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(_make_multipage_pdf(20))
        (root / "static").symlink_to(ROOT / "static")

        cfg = Config(
            app_dir=root,
            port=0,
            host="127.0.0.1",
            media_dirs=[MediaDir(path=str(root / "comics"), content_type="comics")],
            require_viewer_login=True,
        )
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        self.app = Application(cfg)
        self.app.books.scan()
        self.app.progress.create_user("alice", hash_password("PassAlice1!"))
        self.httpd = create_server(self.app)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch()

    def tearDown(self):
        self.browser.close()
        self.pw.stop()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.shutdown()
        self.tmp.cleanup()

    def test_books_hub_cbz_reader_modes_progress_and_mobile_layout(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        page.goto(f"{self.base_url}/")
        page.fill("#auth-username", "alice")
        page.fill("#auth-password", "PassAlice1!")
        page.click("#auth-submit")
        expect(page.locator("#nav-books")).to_be_visible()
        page.click("#nav-books")
        page.wait_for_url("**/books**")

        expect(page.locator("#books-grid")).to_contain_text("Starlight Pilot")
        expect(page.locator("#books-rescan-btn")).to_be_visible()
        header_h = page.locator("#topbar").evaluate("el => Math.round(el.getBoundingClientRect().height)")
        self.assertEqual(header_h, 72)
        body_font = page.evaluate("getComputedStyle(document.body).fontFamily")
        self.assertIn("Inter", body_font)
        overflow_desktop = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_desktop, 0)

        # Open reader; Manga=Yes defaults direction to RTL
        page.locator("#books-grid .book-card", has_text="Starlight Pilot").click()
        expect(page.locator("#reader")).to_be_visible()
        expect(page.locator("#reader-title")).to_have_text("Starlight Pilot")
        expect(page.locator("#reader-dir")).to_have_text("RTL")
        expect(page.locator("#reader-page-label")).to_have_text("Page 1 / 3")

        # Advance to page 2 and switch modes (double -> webtoon) and fit mode
        page.click("#reader-next")
        expect(page.locator("#reader-page-label")).to_have_text("Page 2 / 3")
        page.select_option("#reader-fit", "width")
        expect(page.locator("#reader")).to_have_class("reader fit-width")
        page.select_option("#reader-fit", "screen")
        page.select_option("#reader-mode", "double")
        expect(page.locator("#reader")).to_have_class("reader mode-double")
        self.assertEqual(page.locator("#reader-pages img").count(), 2)
        # Allow debounced progress save to persist page 2 before switching issues
        page.wait_for_timeout(500)
        # Advancing past the last spread auto-opens the next issue in series
        page.click("#reader-next")
        expect(page.locator("#reader-title")).to_have_text("Starlight Next")
        page.click("#reader-prev-book")
        expect(page.locator("#reader-title")).to_have_text("Starlight Pilot")
        expect(page.locator("#reader-page-label")).to_have_text("Page 2 / 3")
        page.select_option("#reader-mode", "webtoon")
        expect(page.locator("#reader")).to_have_class("reader mode-webtoon")
        self.assertEqual(page.locator("#reader-pages img").count(), 3)

        # Allow debounced progress save (350ms) to persist
        page.wait_for_timeout(600)
        page.click("#reader-close")
        expect(page.locator("#reader")).to_be_hidden()

        expect(page.locator("#continue-section")).to_be_visible()
        expect(page.locator("#continue-grid")).to_contain_text("Page 2 / 3")

        # Series filter shows active banner and EPUB opens in typography reader
        page.click("#tab-series")
        page.locator("#series-grid .book-card", has_text="Star Manga").click()
        expect(page.locator("#series-banner")).to_be_visible()
        expect(page.locator("#series-banner-name")).to_have_text("Star Manga")
        page.click("#series-back-btn")
        expect(page.locator("#panel-series")).to_be_visible()
        page.click("#tab-all")
        page.locator("#books-grid .book-card", has_text="Orbit Story").click()
        expect(page.locator("#reader")).to_have_class("reader is-epub")
        expect(page.locator("#reader")).to_have_attribute("data-epub-layout", "spread")
        self.assertEqual(page.locator("#reader-download").count(), 0)
        expect(page.locator(".reader-epub-body")).to_contain_text("Hello from Orbit.")
        sheet_h = page.locator(".reader-epub-body").evaluate("el => el.getBoundingClientRect().height")
        self.assertGreaterEqual(sheet_h, 700)
        page.click("#reader-appearance-btn")
        expect(page.locator("#reader-appearance-pop")).to_be_visible()
        page.click("#reader-font-inc")
        expect(page.locator("#reader-fs-label")).to_have_text("20px")
        page.click("[data-rsurface='daylight']")
        expect(page.locator("#reader")).to_have_attribute("data-reader-surface", "daylight")
        page.click("[data-rsurface='obsidian']")
        page.click("#reader-drawer-btn")
        expect(page.locator("#reader-drawer")).to_be_visible()
        page.click("#reader-search-btn")
        expect(page.locator("#reader-search-bar")).to_be_visible()
        page.fill("#reader-search-input", "Orbit")
        expect(page.locator("#reader-search-count")).to_contain_text("1 /")
        page.click("#reader-search-close")
        # Reloading /books?read=... keeps the open book open instead of returning to the hub.
        self.assertIn("read=", page.url)
        page.reload()
        expect(page.locator("#reader")).to_be_visible()
        expect(page.locator(".reader-epub-body")).to_contain_text("Hello from Orbit.")
        page.click("#reader-close")
        self.assertNotIn("read=", page.url)

        # Check phone viewport has zero horizontal overflow
        page.set_viewport_size({"width": 375, "height": 812})
        overflow_phone = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow_phone, 0)
        ctx.close()

    def test_pdf_reader_security_virtualization_and_lifecycle(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.add_init_script("""
          window.__pdfGetDocCalls = [];
          window.__pdfGetDocOverride = null;
          var origAppend = Node.prototype.appendChild;
          Node.prototype.appendChild = function (node) {
            if (node && node.tagName === 'SCRIPT' && /pdf\\.min\\.js/.test(node.src || '')) {
              var origOnload = node.onload;
              node.onload = function (ev) {
                var lib = window.pdfjsLib;
                if (lib && !lib.__ljWrapped) {
                  var realGetDoc = lib.getDocument.bind(lib);
                  var proxy = new Proxy(lib, {
                    get: function (target, prop) {
                      if (prop === '__ljWrapped') { return true; }
                      if (prop === 'getDocument') {
                        return function (opts) {
                          window.__pdfGetDocCalls.push({
                            url: opts && opts.url,
                            isEvalSupported: opts && opts.isEvalSupported,
                            withCredentials: opts && opts.withCredentials
                          });
                          if (typeof window.__pdfGetDocOverride === 'function') {
                            return window.__pdfGetDocOverride(opts);
                          }
                          return realGetDoc(opts);
                        };
                      }
                      var v = target[prop];
                      return typeof v === 'function' ? v.bind(target) : v;
                    }
                  });
                  try { window.pdfjsLib = proxy; } catch (e) {}
                }
                if (typeof origOnload === 'function') { return origOnload.call(this, ev); }
              };
            }
            return origAppend.call(this, node);
          };
        """)

        page.goto(f"{self.base_url}/")
        page.fill("#auth-username", "alice")
        page.fill("#auth-password", "PassAlice1!")
        page.click("#auth-submit")
        expect(page.locator("#nav-books")).to_be_visible()
        page.click("#nav-books")
        page.wait_for_url("**/books**")

        # 1. Open real 20-page PDF and verify isEvalSupported: false (CVE-2024-4367)
        page.locator("#books-grid .book-card", has_text="BigDoc").click()
        expect(page.locator("#reader")).to_be_visible()
        expect(page.locator("#reader-pages canvas")).to_have_count(1, timeout=15000)
        expect(page.locator("#reader-page-label")).to_have_text("Page 1 / 20")

        calls = page.evaluate("window.__pdfGetDocCalls")
        self.assertGreaterEqual(len(calls), 1)
        for call in calls:
            self.assertIs(call["isEvalSupported"], False)

        # 2. Switch to Webtoon mode: 20 lightweight slots, strictly bounded live canvases
        page.select_option("#reader-mode", "webtoon")
        expect(page.locator("#reader-pages .reader-pdf-slot")).to_have_count(20, timeout=15000)
        page.wait_for_function("() => document.querySelectorAll('#reader-pages canvas').length >= 1")
        page.wait_for_timeout(400)
        initial_canvases = page.locator("#reader-pages canvas").count()
        initial_scroll_h = page.locator("#reader-stage").evaluate("el => el.scrollHeight")
        self.assertLessEqual(initial_canvases, 10)
        self.assertLess(initial_canvases, 20)

        # Scroll through enough pages (>10) to trigger eviction and verify bounds at every stop
        for target_page in [3, 5, 7, 9, 11, 13, 15, 17, 19, 20]:
            page.locator(f'.reader-pdf-slot[data-page="{target_page}"]').evaluate("el => el.scrollIntoView({ block: 'start' })")
            page.wait_for_function(
                f"() => !!document.querySelector('.reader-pdf-slot[data-page=\"{target_page}\"] canvas')",
                timeout=15000,
            )
            page.wait_for_timeout(120)
            self.assertLessEqual(page.locator("#reader-pages canvas").count(), 10)
        bottom_canvases = page.locator("#reader-pages canvas").count()
        bottom_scroll_h = page.locator("#reader-stage").evaluate("el => el.scrollHeight")
        self.assertLessEqual(bottom_canvases, 10)
        present_pages = page.evaluate(
            "() => Array.from(document.querySelectorAll('.reader-pdf-slot')).filter(s => s.querySelector('canvas')).map(s => Number(s.getAttribute('data-page')))"
        )
        self.assertEqual(
            page.locator('.reader-pdf-slot[data-page="1"] canvas').count(),
            0,
            f"Off-screen page 1 canvas should be evicted once >10 pages visited; present={present_pages}",
        )
        # Slot heights match real pages so total scrollHeight stays stable
        self.assertAlmostEqual(bottom_scroll_h, initial_scroll_h, delta=20)

        # Scroll back to middle (page 10) and verify virtualization stays bounded
        page.locator("#reader-stage").evaluate("el => { el.scrollTop = Math.floor(el.scrollHeight * 0.45); }")
        page.wait_for_function(
            "() => !!document.querySelector('.reader-pdf-slot[data-page=\"10\"] canvas')",
            timeout=15000,
        )
        self.assertLessEqual(page.locator("#reader-pages canvas").count(), 10)

        # 3. Verify concurrent loadDocument() race cancellation and same-book dedup
        race_result = page.evaluate("""async () => {
          var mod = window.LiteJelly.pdfReader;
          mod.destroy();
          var calls = [];
          function makeFakeDoc(id, pages) {
            var destroyed = false;
            return {
              id: id,
              numPages: pages,
              get destroyed() { return destroyed; },
              destroy: function () { destroyed = true; },
              getOutline: function () { return Promise.resolve([]); },
              getPage: function (n) {
                return Promise.resolve({
                  getViewport: function (opts) {
                    return { width: 400 * opts.scale, height: 500 * opts.scale };
                  },
                  render: function () {
                    return { promise: Promise.resolve(), cancel: function () {} };
                  }
                });
              }
            };
          }
          window.__pdfGetDocOverride = function (opts) {
            var resolveFn;
            var taskDestroyed = false;
            var rec = {
              url: opts.url,
              isEvalSupported: opts.isEvalSupported,
              resolve: function (d) { resolveFn(d); },
              get taskDestroyed() { return taskDestroyed; },
              doc: null
            };
            calls.push(rec);
            return {
              promise: new Promise(function (res) { resolveFn = res; }),
              destroy: function () { taskDestroyed = true; }
            };
          };
          var box = document.createElement('div');
          try {
            // Same-book concurrent calls should dedupe to 1 getDocument()
            var p1 = mod.render({ book: { id: 'same' }, container: box, page: 1, mode: 'single' });
            var p2 = mod.render({ book: { id: 'same' }, container: box, page: 1, mode: 'single' });
            await new Promise(function (r) { setTimeout(r, 0); });
            var dedupCount = calls.length;
            var sameDoc = makeFakeDoc('same', 3);
            calls[0].doc = sameDoc;
            calls[0].resolve(sameDoc);
            await Promise.all([p1, p2]);

            // Different-book race: bookA resolves AFTER bookB -> bookA must be destroyed
            var metaPages = [];
            var pA = mod.render({
              book: { id: 'bookA' },
              container: box,
              page: 1,
              mode: 'single',
              onMeta: function (n) { metaPages.push('A:' + n); }
            });
            await new Promise(function (r) { setTimeout(r, 0); });
            var pB = mod.render({
              book: { id: 'bookB' },
              container: box,
              page: 1,
              mode: 'single',
              onMeta: function (n) { metaPages.push('B:' + n); }
            });
            await new Promise(function (r) { setTimeout(r, 0); });
            var callA = calls[1];
            var callB = calls[2];
            var docA = makeFakeDoc('A', 99);
            var docB = makeFakeDoc('B', 7);
            callB.resolve(docB);
            await pB;
            callA.resolve(docA);
            await pA;
            var docBAliveAfterRace = !docB.destroyed;
            var canvasCountAfterRace = box.querySelectorAll('canvas').length;

            // Destroy while in-flight -> late doc destroyed cleanly
            var pC = mod.render({
              book: { id: 'bookC' },
              container: box,
              page: 1,
              mode: 'single',
              onMeta: function (n) { metaPages.push('C:' + n); }
            });
            await new Promise(function (r) { setTimeout(r, 0); });
            var callC = calls[3];
            mod.destroy();
            var docC = makeFakeDoc('C', 42);
            callC.resolve(docC);
            await pC;

            return {
              dedupCount: dedupCount,
              allNoEval: calls.every(function (c) { return c.isEvalSupported === false; }),
              taskADestroyed: callA.taskDestroyed,
              docADestroyed: docA.destroyed,
              docBAliveAfterRace: docBAliveAfterRace,
              docBDestroyedAfterDestroy: docB.destroyed,
              docCDestroyed: docC.destroyed,
              metaPages: metaPages,
              canvasCountAfterRace: canvasCountAfterRace
            };
          } finally {
            window.__pdfGetDocOverride = null;
          }
        }""")
        self.assertEqual(race_result["dedupCount"], 1)
        self.assertTrue(race_result["allNoEval"])
        self.assertTrue(race_result["taskADestroyed"])
        self.assertTrue(race_result["docADestroyed"])
        self.assertTrue(race_result["docBAliveAfterRace"])
        self.assertTrue(race_result["docBDestroyedAfterDestroy"])
        self.assertTrue(race_result["docCDestroyed"])
        self.assertEqual(race_result["metaPages"], ["B:7"])
        self.assertEqual(race_result["canvasCountAfterRace"], 1)
        self.assertEqual(page_errors, [])
        ctx.close()


if __name__ == "__main__":
    unittest.main()
