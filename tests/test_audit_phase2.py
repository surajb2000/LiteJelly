"""Regression tests for Phase 2 audit fixes (R1, R2, R3, S1, S4, S5)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from litejelly import config as cfg_mod
from litejelly import music_routes
from litejelly.config import Config
from litejelly.extensions import ExtensionInstallError, ExtensionManager
from litejelly.hls import HlsManager
from litejelly.store import ProgressStore
from litejelly.web import MAX_PER_IP_CONNECTIONS, LiteJellyHTTPServer, Application, RequestHandler


class _FakeProc:
    def __init__(self):
        self.returncode = None
        self.stdout = None
        self.stderr = None
        self._exit = threading.Event()

    def poll(self):
        return 0 if self._exit.is_set() else None

    def terminate(self):
        self.returncode = 0
        self._exit.set()

    def kill(self):
        self.returncode = -9
        self._exit.set()

    def wait(self, timeout=None):
        self._exit.wait(timeout=timeout)
        return 0 if self._exit.is_set() else None


class Phase2AuditFixTests(unittest.TestCase):
    def test_r1_missing_media_dir_is_preserved_across_load_and_marked_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "unplugged_drive"
            warnings: list[str] = []
            dirs = cfg_mod._resolve_media_dirs(
                [{"path": str(missing_dir), "content_type": "movies", "label": "USB Drive"}],
                warnings,
            )
            self.assertEqual(len(dirs), 1)
            self.assertEqual(dirs[0].path, str(missing_dir))
            self.assertEqual(dirs[0].label, "USB Drive")
            self.assertTrue(any("not found" in w.lower() or "inaccessible" in w.lower() for w in warnings))

            cfg = Config(app_dir=Path(tmp), media_dirs=dirs)
            admin_dict = cfg.to_admin_dict()
            self.assertFalse(admin_dict["media_dirs"][0]["available"])
            missing_dir.mkdir()
            self.assertTrue(cfg.to_admin_dict()["media_dirs"][0]["available"])

    @unittest.skipIf(os.name == "nt", "POSIX SIGTERM test")
    def test_r2_server_sigterm_shuts_down_cleanly(self):
        # Verify server.py registers SIGTERM handler and returns cleanly without hanging.
        code = (
            "import os, signal, threading, time, server, tempfile\n"
            "from pathlib import Path\n"
            "with tempfile.TemporaryDirectory() as tmp:\n"
            "    orig = server.Path\n"
            "    t = threading.Thread(target=lambda: (time.sleep(0.4), os.kill(os.getpid(), signal.SIGTERM)), daemon=True)\n"
            "    t.start()\n"
            "    rc = server.main(['--local', '--port', '0'])\n"
            "    raise SystemExit(rc)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_r3_concurrent_hls_ensure_session_spawns_one_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            tools = mock.MagicMock()
            tools.available = True
            sem_inner = threading.BoundedSemaphore(2)
            tools.transcode_sem = mock.MagicMock()
            tools.transcode_sem.full.return_value = False
            tools.transcode_sem.acquire.side_effect = sem_inner.acquire
            tools.transcode_sem.release.side_effect = sem_inner.release
            mgr = HlsManager(Path(tmp), tools)
            spawns = []
            spawn_lock = threading.Lock()
            gate = threading.Event()

            def fake_popen(_cmd, **_kw):
                with spawn_lock:
                    spawns.append(1)
                gate.wait(timeout=2.0)
                return _FakeProc()

            results = []
            with mock.patch("litejelly.hls.popen_quiet", side_effect=fake_popen):
                def worker():
                    sess = mgr.ensure_session("vid1", "key1", 0.0, lambda d: ["ffmpeg", str(d / "stream.m3u8")])
                    results.append(sess.run_id)

                t1 = threading.Thread(target=worker)
                t2 = threading.Thread(target=worker)
                t1.start()
                t2.start()
                time.sleep(0.15)
                gate.set()
                t1.join(timeout=3)
                t2.join(timeout=3)

            self.assertEqual(len(spawns), 1)
            self.assertEqual(len(results), 2)
            self.assertEqual(results[0], results[1])
            mgr.close()

    def test_s1_music_transcode_semaphore_is_bounded_and_separate(self):
        self.assertGreaterEqual(music_routes.MAX_AUDIO_TRANSCODES, 1)
        self.assertLessEqual(music_routes.MAX_AUDIO_TRANSCODES, 8)
        acquired = []
        try:
            for _ in range(music_routes.MAX_AUDIO_TRANSCODES):
                self.assertTrue(music_routes._AUDIO_SEM.acquire(blocking=False))
                acquired.append(1)
            self.assertFalse(music_routes._AUDIO_SEM.acquire(blocking=False))
        finally:
            for _ in acquired:
                music_routes._AUDIO_SEM.release()

    def test_s4_per_ip_connection_limit_configured(self):
        self.assertGreaterEqual(MAX_PER_IP_CONNECTIONS, 8)
        self.assertLessEqual(RequestHandler.timeout, 10)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp), port=0, host="127.0.0.1")
            app = Application(cfg)
            srv = LiteJellyHTTPServer(("127.0.0.1", 0), RequestHandler, app)
            try:
                srv._ip_counts["1.2.3.4"] = MAX_PER_IP_CONNECTIONS
                fake_req = mock.MagicMock()
                srv.process_request(fake_req, ("1.2.3.4", 5555))
                fake_req.sendall.assert_called_once()
                self.assertIn(b"503 Service Unavailable", fake_req.sendall.call_args[0][0])
            finally:
                srv.server_close()
                app.shutdown()

    def test_s5_repo_install_without_sha256_requires_explicit_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp))
            store = ProgressStore(cfg.db_path)
            try:
                mgr = ExtensionManager(store, cfg)
                store.upsert_ext_repo(
                    "repo_test",
                    name="Test Repo",
                    url="https://repo.example.test/index.json",
                    manifest={
                        "name": "Test Repo",
                        "packages": [{
                            "id": "unsigned_ext",
                            "name": "Unsigned Ext",
                            "version": "1.0.0",
                            "download_url": "https://repo.example.test/unsigned.zip",
                            "sha256": "",
                        }],
                    },
                )
                with mock.patch.object(mgr, "_fetch_remote_bytes", return_value=b"not-a-zip"):
                    with self.assertRaises(ExtensionInstallError) as ctx:
                        mgr.install_from_repo("repo_test", "unsigned_ext")
                    self.assertIn("SHA-256", str(ctx.exception))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
