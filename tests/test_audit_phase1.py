"""Regression tests for Phase 1 audit fixes (S2, S3, B1, B3)."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from litejelly import auth as admin_accounts
from litejelly import auth_routes, playback
from litejelly.config import Config
from litejelly.streaming import content_disposition_attachment
from litejelly.web import Application, create_server


class Phase1AuditFixTests(unittest.TestCase):
    def test_s2_dummy_hash_uses_default_pbkdf2_iterations(self):
        parts = auth_routes._DUMMY_PW_HASH.split("$")
        self.assertEqual(parts[0], "pbkdf2_sha256")
        self.assertEqual(int(parts[1]), admin_accounts.PBKDF2_ITERATIONS)

    def test_b1_content_disposition_handles_non_latin_filenames(self):
        ascii_hdr = content_disposition_attachment("song.flac")
        self.assertEqual(ascii_hdr, 'attachment; filename="song.flac"')

        jp_hdr = content_disposition_attachment("夜に駆ける.flac")
        jp_hdr.encode("latin-1")  # Must never raise UnicodeEncodeError in http.server
        self.assertIn('filename=".flac"', jp_hdr)
        self.assertIn("filename*=UTF-8''", jp_hdr)
        self.assertIn("%E5%A4%9C", jp_hdr)

    def test_b3_audio_delay_rejects_non_finite_values(self):
        for raw in ("nan", "inf", "-inf", "NaN"):
            self.assertEqual(playback._audio_delay_ms(None, None, {"adelay": [raw]}), 0.0)
        self.assertEqual(playback._audio_delay_ms(None, None, {"adelay": ["99999"]}), 5000.0)
        self.assertEqual(playback._audio_delay_ms(None, None, {"adelay": ["-99999"]}), -5000.0)

    def test_s3_non_ascii_admin_username_can_sign_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(app_dir=Path(tmp), port=0, host="127.0.0.1")
            app = Application(cfg)
            server = create_server(app)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def post(path: str, payload: dict) -> tuple[int, dict]:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request(
                        "POST",
                        path,
                        body=json.dumps(payload).encode("utf-8"),
                        headers={
                            "Host": f"127.0.0.1:{port}",
                            "Origin": f"http://127.0.0.1:{port}",
                            "Content-Type": "application/json",
                        },
                    )
                    resp = conn.getresponse()
                    data = json.loads(resp.read() or b"{}")
                    conn.close()
                    return resp.status, data

                st, _ = post("/api/admin/setup", {"username": "José", "password": "Password123!"})
                self.assertEqual(st, 200)
                st_ok, data_ok = post("/api/admin/login", {"username": "José", "password": "Password123!"})
                self.assertEqual(st_ok, 200)
                self.assertTrue(data_ok.get("ok"))
                st_bad, _ = post("/api/admin/login", {"username": "María", "password": "Password123!"})
                self.assertEqual(st_bad, 401)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
                app.shutdown()


if __name__ == "__main__":
    unittest.main()
