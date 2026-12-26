"""Behavioral tests for optional stdlib HTTPS/TLS (SEC1) and Secure cookies."""

from __future__ import annotations

import json
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from litejelly import admin as admin_auth
from litejelly.auth import hash_password
from litejelly.config import Config, load_config
from litejelly.web import Application, create_server


def _generate_self_signed_cert(out_dir: Path) -> tuple[Path, Path] | None:
    cert = out_dir / "cert.pem"
    key = out_dir / "key.pem"
    openssl = shutil.which("openssl")
    if openssl:
        proc = subprocess.run(
            [
                openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key), "-out", str(cert),
                "-days", "1", "-subj", "/CN=127.0.0.1",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and cert.is_file() and key.is_file():
            return cert, key
    return None


class TlsTests(unittest.TestCase):
    def test_cookie_secure_flag_is_opt_in(self):
        self.assertNotIn("Secure", admin_auth.build_cookie("tok", 60))
        self.assertIn("Secure", admin_auth.build_cookie("tok", 60, secure=True))
        self.assertNotIn("Secure", admin_auth.build_viewer_cookie("tok", 60))
        self.assertIn("Secure", admin_auth.build_viewer_cookie("tok", 60, secure=True))
        self.assertIn("Secure", admin_auth.build_vault_cookie(["a", "b"], 60, secure=True))
        self.assertIn("Secure", admin_auth.clear_cookie(secure=True))
        self.assertIn("Secure", admin_auth.clear_viewer_cookie(secure=True))
        self.assertIn("Secure", admin_auth.clear_vault_cookie(secure=True))

    def test_half_configured_tls_warns_and_falls_back_to_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.json").write_text(
                json.dumps({"tls_cert": "/tmp/only-cert.pem"}),
                encoding="utf-8",
            )
            cfg, warnings = load_config(root)
            self.assertFalse(cfg.tls_enabled)
            self.assertEqual(cfg.tls_cert, "")
            self.assertTrue(any("tls_cert" in w and "tls_key" in w for w in warnings))

    def test_missing_tls_files_fail_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                app_dir=root,
                port=0,
                host="127.0.0.1",
                tls_cert=str(root / "missing.pem"),
                tls_key=str(root / "missing.key"),
            )
            cfg.cache_dir.mkdir(parents=True, exist_ok=True)
            app = Application(cfg)
            try:
                with self.assertRaises(FileNotFoundError):
                    create_server(app)
            finally:
                app.shutdown()

    def test_real_https_serves_api_hides_paths_and_sets_secure_cookies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pair = _generate_self_signed_cert(root)
            if pair is None:
                self.skipTest("openssl is not available to generate a self-signed cert")
            cert, key = pair
            cfg = Config(
                app_dir=root,
                port=0,
                host="127.0.0.1",
                tls_cert=str(cert),
                tls_key=str(key),
                require_viewer_login=True,
            )
            cfg.cache_dir.mkdir(parents=True, exist_ok=True)
            app = Application(cfg)
            self.assertTrue(app.mdns.status()["url"].startswith("https://"))
            app.progress.create_user("alice", hash_password("PassAlice1!"))
            httpd = create_server(app)
            self.assertTrue(httpd.is_tls)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            ctx = ssl._create_unverified_context()
            try:
                with urllib.request.urlopen(
                    f"https://127.0.0.1:{port}/api/config", context=ctx, timeout=5
                ) as resp:
                    public_cfg = json.loads(resp.read().decode("utf-8"))
                self.assertNotIn("tls_cert", public_cfg)
                self.assertNotIn("tls_key", public_cfg)
                self.assertNotIn(str(cert), json.dumps(public_cfg))

                req = urllib.request.Request(
                    f"https://127.0.0.1:{port}/api/auth/login",
                    data=json.dumps({"username": "alice", "password": "PassAlice1!"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": f"https://127.0.0.1:{port}"},
                    method="POST",
                )
                with urllib.request.urlopen(req, context=ctx, timeout=5) as resp:
                    set_cookies = resp.headers.get_all("Set-Cookie") or []
                self.assertGreaterEqual(len(set_cookies), 2)
                for cookie in set_cookies:
                    self.assertIn("Secure", cookie)
                    self.assertIn("HttpOnly", cookie)

                qc_req = urllib.request.Request(
                    f"https://127.0.0.1:{port}/api/auth/quick-connect",
                    data=b"{}",
                    headers={"Content-Type": "application/json", "Origin": f"https://127.0.0.1:{port}"},
                    method="POST",
                )
                with urllib.request.urlopen(qc_req, context=ctx, timeout=5) as resp:
                    qc = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(qc["pair_url"].startswith("https://"))
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.shutdown()

    def test_stalled_raw_connection_does_not_block_https_clients(self):
        import socket

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pair = _generate_self_signed_cert(root)
            if pair is None:
                self.skipTest("openssl is not available to generate a self-signed cert")
            cert, key = pair
            cfg = Config(app_dir=root, port=0, host="127.0.0.1", tls_cert=str(cert), tls_key=str(key))
            cfg.cache_dir.mkdir(parents=True, exist_ok=True)
            app = Application(cfg)
            httpd = create_server(app)
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            ctx = ssl._create_unverified_context()
            stalled = socket.create_connection(("127.0.0.1", port), timeout=5)
            try:
                # Even with a silent speculative TCP connection open, HTTPS must answer immediately.
                with urllib.request.urlopen(
                    f"https://127.0.0.1:{port}/api/config", context=ctx, timeout=3
                ) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                stalled.close()
                httpd.shutdown()
                httpd.server_close()
                app.shutdown()

    def test_trusted_proxy_https_sets_secure_cookie_on_http_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                app_dir=root,
                port=0,
                host="127.0.0.1",
                trusted_proxies=["127.0.0.1"],
                require_viewer_login=True,
            )
            cfg.cache_dir.mkdir(parents=True, exist_ok=True)
            app = Application(cfg)
            self.assertTrue(app.mdns.status()["url"].startswith("http://"))
            app.progress.create_user("alice", hash_password("PassAlice1!"))
            httpd = create_server(app)
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/auth/login",
                    data=json.dumps({"username": "alice", "password": "PassAlice1!"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Origin": f"http://127.0.0.1:{port}",
                        "X-Forwarded-Proto": "https",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    set_cookies = resp.headers.get_all("Set-Cookie") or []
                self.assertTrue(set_cookies)
                for cookie in set_cookies:
                    self.assertIn("Secure", cookie)
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.shutdown()


if __name__ == "__main__":
    unittest.main()
