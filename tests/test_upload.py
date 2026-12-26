import base64
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
import zlib

from codex_provider_launcher import upload
from codex_provider_launcher.profiles import new_profile
from codex_provider_launcher.relay import AccountRelay


class UploadTests(unittest.TestCase):
    def test_json_chunk_boundaries_and_nested_metadata(self):
        raw = json.dumps({"input": [{"model": "nested", "service_tier": "default",
                                     "data": '中"\\\t\n' * 350, "a": [None, True, False, -2.1e-10, {}, []]}],
                          "model": "test", "service_tier": "priority"}, ensure_ascii=False).encode()
        for size in (1, 2, 3, 5, 14, 123, len(raw)):
            chunks = (raw[i:i+size] for i in range(0, len(raw), size))
            self.assertEqual(upload._metadata(chunks), {"model": "test", "service_tier": "priority"})
        self.assertEqual(upload._metadata([b'{"mo\\u0', b'064el":"a"}']), {"model": "a"})

    def test_invalid_input_and_short_upload(self):
        for raw in (b'[]', b'{"x":01}', b'{"a":[1,]}', b'{"a":2,}', b'{}{}', b'{"x":"bad\\q"}',
                    b'{"a":"\xff"}', b'{"a":"\t"}', b'{"k":tru', b'{', b'{}bad', b'{"x":[}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                upload._metadata([raw])
        for length in (3, upload.MIB, upload.MAX_BODY + 1):
            with self.assertRaises(ValueError), upload.prepare_upload(io.BytesIO(b"{}"), length, False):
                self.fail("invalid request admitted")

    def test_high_ratio_identity_and_automatic_cleanup(self):
        raw = b'{"input":"' + b'x' * upload.MIB + b'"}'
        for compress in (True, False):
            with upload.prepare_upload(io.BytesIO(raw), len(raw), compress) as (stream, size, encoded, _):
                self.assertFalse(encoded)
                self.assertEqual(size, len(raw))
                self.assertEqual(b''.join(stream), raw)

    def test_preference_scoped_to_profile_and_endpoint(self):
        with tempfile.TemporaryDirectory() as d, patch.object(upload, "data_dir", return_value=Path(d)):
            p = new_profile("fixture", "responses", "https://example.com/v1", "auto")
            self.assertFalse(upload.compression_enabled(p))
            upload.set_compression(p, True)
            self.assertTrue(upload.compression_enabled(p))
            p.base_url = "https://other.example/v1"
            self.assertFalse(upload.compression_enabled(p))
            p.base_url = "https://example.com/v1"
            upload.set_compression(p, False)
            self.assertFalse(upload.compression_enabled(p))

    def test_relay_large_upload(self):
        seen = []

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                size = int(self.headers["Content-Length"])
                compressed = self.headers.get("Content-Encoding") == "gzip"
                decoder = zlib.decompressobj(31) if compressed else None
                digest = hashlib.sha256()
                for block in upload._blocks(self.rfile, size):
                    digest.update(decoder.decompress(block) if decoder else block)
                if decoder:
                    digest.update(decoder.flush())
                seen.append((self.path, size, compressed, digest.digest(),
                             self.headers.get("Transfer-Encoding"), self.headers.get("Authorization")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"done")

        server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as d, patch.object(upload, "data_dir", return_value=Path(d)):
            p = new_profile("test", "responses", f"http://127.0.0.1:{server.server_port}/v1", "auto")
            upload.set_compression(p, True)
            with AccountRelay(p, "fixture-only", Path(d)) as relay:
                auth = {"Authorization": "Bearer " + relay.master, "Content-Type": "application/json"}
                def post(path, size, body):
                    conn = http.client.HTTPConnection("127.0.0.1", relay.server.server_port, timeout=60)
                    try:
                        conn.request("POST", path, body, {**auth, "Content-Length": str(size)})
                        response = conn.getresponse()
                        return response.status, response.read()
                    finally:
                        conn.close()
                self.assertEqual(post("/v1/responses", upload.MAX_BODY + 1, None)[0], 413)
                self.assertEqual(post("/v1/responses", 1, b"{")[0], 400)
                self.assertFalse(seen)
                prefix = b'{"input":"'
                suffix = b'","model":"fixture","service_tier":"priority"}'
                piece = base64.b64encode(os.urandom(12288))
                for path, size in [("/v1/responses", 128 * upload.MIB),
                                   ("/v1/responses/compact", 64 * upload.MIB + 1)]:
                    digest = hashlib.sha256()
                    def blocks():
                        digest.update(prefix)
                        yield prefix
                        remaining = size - len(prefix) - len(suffix)
                        while remaining:
                            chunk = piece[:remaining]
                            digest.update(chunk)
                            yield chunk
                            remaining -= len(chunk)
                        digest.update(suffix)
                        yield suffix
                    self.assertEqual(post(path, size, blocks()), (200, b"done"))
                    self.assertLess(seen[-1][1], size)
                    self.assertEqual(seen[-1], (path, seen[-1][1], True, digest.digest(), None, "Bearer fixture-only"))
                    self.assertEqual(relay.last_request["service_tier"], "priority")
                    self.assertEqual(relay.last_request["model"], "fixture")
                self.assertEqual(len(seen), 2)
