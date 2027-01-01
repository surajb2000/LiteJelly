"""Architectural guardrails, security boundaries, and frontend-backend API contracts.

These checks turn the rules in CONTRIBUTING.md from prose into executable
invariants using Python's standard library only:
  1. Backend module layer DAG (no upward or circular imports, no web re-exports).
  2. Admin & sensitive route guard verification (AST-checked).
  3. Public vs admin configuration isolation.
  4. Live HTTP API contract tests matching every endpoint and payload key
     consumed by static/app.js and static/admin.js.
  5. Frontend payload budget guard.

Run with:  python -m unittest tests.test_architecture -v
"""

from __future__ import annotations

import ast
import gzip
import http.client
import json
import logging
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from litejelly.config import Config, MediaDir, load_config
from litejelly.web import Application, create_server

for _name in ("litejelly", "litejelly.web", "litejelly.library", "litejelly.admin",
              "litejelly.auth", "litejelly.thumbnails", "litejelly.streaming"):
    logging.getLogger(_name).setLevel(logging.CRITICAL)

PACKAGE_DIR = ROOT / "litejelly"
STATIC_DIR = ROOT / "static"

# Explicit dependency tiers: lower tiers must never import higher tiers.
# Any new module added to litejelly/ must be assigned a tier here so
# architectural boundaries cannot drift silently.
MODULE_TIERS: dict[str, int] = {
    # Tier 0: foundation & pure storage/security primitives
    "__init__": 0,
    "paths": 0,
    "logs": 0,
    "net": 0,
    "auth": 0,
    "codecs": 0,
    "metadata": 0,
    "provider_parsers": 0,
    "qr": 0,
    "store": 0,
    "store_migrations": 0,
    "ext_crypto": 0,
    "ext_dom": 0,
    "ext_sdk": 0,
    # Tier 1: media engines, providers, configuration, library index
    "books": 1,
    "chapters": 1,
    "ffmpeg": 1,
    "settings": 1,
    "config": 1,
    "subtitles": 1,
    "thumbnails": 1,
    "images": 1,
    "trickplay": 1,
    "opensubtitles": 1,
    "providers": 1,
    "enrich": 1,
    "trackers": 1,
    "tracker_sync": 1,
    "extensions": 1,
    "library": 1,
    "mdns": 1,
    "music": 1,
    # Tier 2: domain orchestration & stream transport (never imports HTTP layer)
    "ext_proxy": 2,
    "hls": 2,
    "playback": 2,
    "streaming": 2,
    # Tier 3: HTTP delivery & route handlers
    "admin": 3,
    "admin_routes": 3,
    "auth_routes": 3,
    "book_routes": 3,
    "ext_routes": 3,
    "media_routes": 3,
    "music_routes": 3,
    "tracker_routes": 3,
    "web": 3,
}

# Unauthenticated / auth-lifecycle routes under /api/admin/ that intentionally
# do not require an existing authenticated admin session.
AUTH_ENTRY_ROUTES = {
    "/api/admin/session",
    "/api/admin/setup",
    "/api/admin/login",
    "/api/admin/logout",
}

SENSITIVE_ADMIN_WRITE_ROUTES = {
    "/api/subtitles/upload",
}

SENSITIVE_ADMIN_READ_ROUTES = set()

# Realistic anti-bloat ceiling for the TV/Library client payload
# (index.html + stylesheets + scripts, excluding self-hosted fonts and /admin).
CLIENT_RAW_BUDGET_BYTES = 500 * 1024
CLIENT_GZIP_BUDGET_BYTES = 120 * 1024


def _parse_module(module_name: str) -> ast.Module:
    path = PACKAGE_DIR / f"{module_name}.py"
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _relative_imports(module_name: str) -> set[str]:
    tree = _parse_module(module_name)
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            if node.module:
                targets.add(node.module.split(".")[0])
            else:
                for alias in node.names:
                    targets.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.startswith("litejelly."):
                targets.add(node.module.split(".")[1])
    targets.discard(module_name)
    return targets


def _registered_routes() -> dict[tuple[str, str], tuple[str, str]]:
    """Extract {(HTTP_METHOD, path): (OwnerClass, method_name)} from Application.__init__."""
    tree = _parse_module("web")
    routes: dict[tuple[str, str], tuple[str, str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or node.name != "Application":
            continue
        for item in node.body:
            if not isinstance(item, ast.FunctionDef) or item.name != "__init__":
                continue
            for stmt in ast.walk(item):
                if not isinstance(stmt, ast.Assign):
                    continue
                if not any(
                    isinstance(t, ast.Attribute) and t.attr == "routes"
                    for t in stmt.targets
                ):
                    continue
                if not isinstance(stmt.value, ast.Dict):
                    continue
                for k_node, v_node in zip(stmt.value.keys, stmt.value.values):
                    if (isinstance(k_node, ast.Tuple) and len(k_node.elts) == 2
                            and isinstance(k_node.elts[0], ast.Constant)
                            and isinstance(k_node.elts[1], ast.Constant)
                            and isinstance(v_node, ast.Attribute)
                            and isinstance(v_node.value, ast.Name)):
                        routes[(k_node.elts[0].value, k_node.elts[1].value)] = (
                            v_node.value.id, v_node.attr
                        )
    return routes


def _find_handler_ast(module_name: str, class_name: str, method_name: str) -> ast.FunctionDef:
    tree = _parse_module(module_name)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == method_name:
                    return item
    raise AssertionError(f"{module_name}.{class_name}.{method_name} not found")


class ArchitectureLayerTests(unittest.TestCase):
    """Enforce HTTP-layer boundaries, acyclic imports, and Python hygiene."""

    HTTP_LAYER_MODULES = {"admin", "admin_routes", "auth_routes", "ext_routes", "tracker_routes", "web"}

    def test_no_upward_or_circular_imports(self):
        modules = sorted(p.stem for p in PACKAGE_DIR.glob("*.py"))
        graph = {mod: _relative_imports(mod) for mod in modules}
        for mod, deps in graph.items():
            for dep in deps:
                self.assertIn(dep, graph, f"{mod} imports unknown module {dep}")
                if mod not in self.HTTP_LAYER_MODULES:
                    self.assertNotIn(
                        dep, self.HTTP_LAYER_MODULES,
                        f"Layer violation: {mod} must not import HTTP module {dep}",
                    )
                if mod in MODULE_TIERS and dep in MODULE_TIERS:
                    self.assertLessEqual(
                        MODULE_TIERS[dep], MODULE_TIERS[mod],
                        f"Layer violation: {mod} (tier {MODULE_TIERS[mod]}) "
                        f"must not import {dep} (tier {MODULE_TIERS[dep]})",
                    )

        # HTTP sub-rule: handler modules must never import web.
        self.assertNotIn("web", graph["admin_routes"])
        self.assertNotIn("web", graph["admin"])
        self.assertNotIn("web", graph["auth_routes"])
        self.assertNotIn("web", graph["ext_routes"])
        self.assertNotIn("web", graph["tracker_routes"])

        # DFS cycle detection across the package.
        visiting: set[str] = set()
        visited: set[str] = set()

        def dfs(node: str, trail: list[str]) -> None:
            if node in visiting:
                self.fail(f"Circular import detected: {' -> '.join(trail + [node])}")
            if node in visited:
                return
            visiting.add(node)
            for nxt in sorted(graph[node]):
                dfs(nxt, trail + [node])
            visiting.remove(node)
            visited.add(node)

        for mod in sorted(graph):
            dfs(mod, [])

    def test_modules_follow_future_annotations_and_docstrings(self):
        for path in sorted(PACKAGE_DIR.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            self.assertIsNotNone(ast.get_docstring(tree), f"{path.name} lacks a module docstring")
            if path.name == "__init__.py":
                continue
            has_future = any(
                isinstance(n, ast.ImportFrom) and n.module == "__future__"
                and any(a.name == "annotations" for a in n.names)
                for n in tree.body[:10]
            )
            self.assertTrue(has_future, f"{path.name} missing 'from __future__ import annotations'")

    def test_web_does_not_reexport_legacy_private_helpers(self):
        import litejelly.web as web_mod

        for legacy in ("parse_range", "ReadAhead", "_audio_delay_ms",
                       "_audio_index", "_audio_mode", "_audio_tracks"):
            self.assertFalse(
                hasattr(web_mod, legacy),
                f"litejelly.web should not re-export {legacy}; import from owning module",
            )


class SecurityBoundaryTests(unittest.TestCase):
    """Enforce admin trust boundaries and public config redaction."""

    def test_every_admin_and_sensitive_route_guards_with_require_admin(self):
        routes = _registered_routes()
        self.assertGreater(len(routes), 10)

        owner_to_module = {"Routes": "web", "AdminRoutes": "admin_routes"}
        for (method, path), (owner, fn_name) in sorted(routes.items()):
            if path in AUTH_ENTRY_ROUTES:
                continue
            needs_guard = (
                path.startswith("/api/admin/")
                or path in SENSITIVE_ADMIN_WRITE_ROUTES
                or path in SENSITIVE_ADMIN_READ_ROUTES
            )
            if not needs_guard:
                continue

            fn_ast = _find_handler_ast(owner_to_module[owner], owner, fn_name)
            # An early top-level guard must call require_admin before any handler
            # work (reading body, touching app state, or sending responses).
            body = [
                stmt for stmt in fn_ast.body
                if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
            ]
            self.assertTrue(body, f"{owner}.{fn_name} has an empty body")
            guard_call = None
            for stmt in body:
                if isinstance(stmt, ast.If):
                    calls = [
                        n for n in ast.walk(stmt.test)
                        if isinstance(n, ast.Call)
                        and isinstance(n.func, ast.Attribute)
                        and n.func.attr == "require_admin"
                    ]
                    if len(calls) == 1:
                        guard_call = calls[0]
                        break
                has_io = any(
                    isinstance(n, ast.Attribute)
                    and n.attr in {"read_json_body", "send_json", "send_api_error",
                                   "send_bytes", "serve_static_file"}
                    for n in ast.walk(stmt)
                )
                if has_io:
                    break
            self.assertIsNotNone(
                guard_call,
                f"{owner}.{fn_name} for {method} {path} must guard with h.require_admin(...) before handling the request",
            )
            if method == "POST":
                write_true = any(
                    kw.arg == "write"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                    for kw in guard_call.keywords
                )
                self.assertTrue(
                    write_true,
                    f"POST {path} ({owner}.{fn_name}) must pass write=True to require_admin",
                )

    def test_public_config_never_exposes_paths_secrets_or_bind_address(self):
        cfg = Config(
            host="127.0.0.1",
            port=8123,
            media_dirs=[MediaDir(path="C:/SecretMedia", content_type="movies")],
            tmdb_api_key="secret-tmdb",
            omdb_api_key="secret-omdb",
            ffmpeg_path="C:/tools/ffmpeg.exe",
            ffprobe_path="C:/tools/ffprobe.exe",
        )
        public = cfg.to_public_dict()
        self.assertEqual(set(public.keys()), {"server_name", "version"})
        serialized = json.dumps(public)
        for secret in ("SecretMedia", "secret-tmdb", "secret-omdb", "ffmpeg.exe",
                       "ffprobe.exe", "8123", "127.0.0.1"):
            self.assertNotIn(secret, serialized)


class ApiContractTests(unittest.TestCase):
    """Verify frontend endpoint references and live JSON payload shapes stay aligned."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        media = root / "media"
        (media / "Test Show").mkdir(parents=True)
        (media / "Test Show" / "Test.Show.S01E01.mkv").write_bytes(b"0" * 2048)
        (media / "Test Show" / "Test.Show.S01E01.srt").write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8"
        )
        (root / "config.json").write_text(json.dumps({
            "port": 0,
            "host": "127.0.0.1",
            "media_dirs": [str(media)],
        }), encoding="utf-8")

        config, _ = load_config(root)
        config.cache_dir.mkdir(parents=True, exist_ok=True)
        cls.app = Application(config)
        cls.app.library.scan(force=True)
        cls.httpd = create_server(cls.app)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.app.shutdown()
        cls._tmp.cleanup()

    def _get(self, path: str) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, json.loads(body)
        finally:
            conn.close()

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST", path, body=json.dumps(payload),
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, json.loads(body)
        finally:
            conn.close()

    def test_every_api_endpoint_referenced_by_frontend_is_registered(self):
        registered_paths = {path for _method, path in _registered_routes()}
        api_paths: set[str] = set()
        for js_file in STATIC_DIR.glob("*.js"):
            text = js_file.read_text(encoding="utf-8")
            api_paths.update(re.findall(r"""['"](/api/[a-z0-9_/-]+)['"]""", text))

        self.assertGreater(len(api_paths), 15)
        missing = sorted(api_paths - registered_paths)
        self.assertEqual(missing, [], f"Frontend references unregistered API routes: {missing}")

    def test_core_client_api_contracts(self):
        status, cfg = self._get("/api/config")
        self.assertEqual(status, 200)
        self.assertTrue({"server_name", "version", "ffmpeg_available",
                         "ffprobe_available", "media_dir_count"} <= set(cfg))

        status, prof = self._get("/api/profiles")
        self.assertEqual(status, 200)
        self.assertIsInstance(prof.get("profiles"), list)
        self.assertIn("default", prof)
        self.assertGreaterEqual(len(prof["profiles"]), 1)
        self.assertTrue({"id", "name"} <= set(prof["profiles"][0]))

        status, lib = self._get("/api/library")
        self.assertEqual(status, 200)
        self.assertTrue({"videos", "progress", "continue_watching",
                         "status", "ffmpeg_available"} <= set(lib))
        self.assertEqual(len(lib["videos"]), 1)
        video = lib["videos"][0]
        self.assertTrue({"id", "name", "title", "category", "series_id", "genres",
                         "has_poster", "has_backdrop", "modified", "size"} <= set(video))
        video_id = video["id"]
        series_id = video["series_id"]

        status, play = self._get(f"/api/playback?id={video_id}")
        self.assertEqual(status, 200)
        expected_play = {
            "id", "title", "filename", "mode", "badge", "reason", "duration",
            "width", "height", "output_width", "output_height", "video_codec",
            "audio_codec", "audio_tracks", "audio", "audio_level", "video_action",
            "audio_action", "audio_delay_ms", "reorder_delay_ms",
            "target_video_codec", "target_audio_codec", "quality", "qualities",
            "native_seek", "exact_seek", "mime", "url", "subtitles", "resume",
            "next_id", "prev_id", "skip_segments", "skip_pending",
        }
        self.assertTrue(expected_play <= set(play))
        self.assertGreaterEqual(len(play["subtitles"]), 1)

        status, seek = self._get(f"/api/seekpoint?id={video_id}&t=12.5")
        self.assertEqual(status, 200)
        self.assertTrue({"requested", "start", "exact", "direction"} <= set(seek))

        status, skip = self._get(f"/api/skip?id={video_id}")
        self.assertEqual(status, 200)
        self.assertTrue({"skip_segments", "skip_pending"} <= set(skip))

        status, subs = self._get(f"/api/subtitles?id={video_id}")
        self.assertEqual(status, 200)
        self.assertEqual(subs["id"], video_id)
        self.assertIsInstance(subs["subtitles"], list)

        status, details = self._get(f"/api/details?id={video_id}")
        self.assertEqual(status, 200)
        self.assertTrue({"id", "metadata", "has_poster", "has_backdrop"} <= set(details))

        if series_id:
            status, series = self._get(f"/api/series?id={series_id}")
            self.assertEqual(status, 200)
            self.assertTrue({"id", "title", "category", "plot", "genres", "cast",
                             "episodes"} <= set(series))
            self.assertTrue({"id", "season", "episode", "title", "position",
                             "duration", "finished"} <= set(series["episodes"][0]))

        status, saved = self._post("/api/progress", {
            "id": video_id, "position": 30, "duration": 120, "finished": False,
        })
        self.assertEqual(status, 200)
        self.assertTrue({"ok", "position", "duration", "finished"} <= set(saved))
        self.assertTrue(saved.get("ok"))

        status, fetched = self._get(f"/api/progress?id={video_id}")
        self.assertEqual(status, 200)
        self.assertTrue({"video_id", "position", "duration", "finished", "updated_at"} <= set(fetched))
        self.assertEqual(fetched.get("video_id"), video_id)

        status, sess = self._get("/api/admin/session")
        self.assertEqual(status, 200)
        self.assertEqual(sess.get("state"), "setup")
        self.assertTrue({"state", "can_set_up_here", "min_password_length"} <= set(sess))


class FrontendBudgetTests(unittest.TestCase):
    """Keep the TV/library frontend bundle within its measured size budget."""

    def test_client_payload_stays_within_budget(self):
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        assets = ["index.html"]
        assets.extend(re.findall(r'href="/static/([^"]+\.css)"', html))
        assets.extend(re.findall(r'src="/static/([^"]+\.js)"', html))

        raw_total = 0
        gz_total = 0
        breakdown = []
        for name in assets:
            data = (STATIC_DIR / name).read_bytes()
            r = len(data)
            g = len(gzip.compress(data))
            raw_total += r
            gz_total += g
            breakdown.append((r, g, name))

        top = ", ".join(f"{name}={r:,}B/{g:,}B gz" for r, g, name in sorted(breakdown, reverse=True)[:5])
        self.assertLessEqual(
            raw_total, CLIENT_RAW_BUDGET_BYTES,
            f"Client raw payload {raw_total} B exceeds {CLIENT_RAW_BUDGET_BYTES} B budget (largest: {top})",
        )
        self.assertLessEqual(
            gz_total, CLIENT_GZIP_BUDGET_BYTES,
            f"Client gzipped payload {gz_total} B exceeds {CLIENT_GZIP_BUDGET_BYTES} B budget (largest: {top})",
        )


if __name__ == "__main__":
    unittest.main()
