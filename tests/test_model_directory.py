import dataclasses
import gzip
import io
import json
import ssl
import tempfile
import unittest
import urllib.error
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_provider_launcher import catalog, model_directory as transport
from codex_provider_launcher.profiles import new_profile


def reply(raw, encoding="identity", length=None):
    f = io.BytesIO(raw)
    f.headers = {"Content-Encoding": encoding, "Content-Length": str(len(raw) if length is None else length)}
    return f


class ModelDirectoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        stack = ExitStack()
        self.addCleanup(stack.close)
        for module in (catalog, transport):
            stack.enter_context(patch.object(module, "data_dir", return_value=root))
        self.run_cli = stack.enter_context(patch.object(catalog.subprocess, "run",
            return_value=SimpleNamespace(returncode=0, stdout="codex-cli 1.0")))
        self.get = stack.enter_context(patch.object(transport, "build_api_opener")).return_value.open
        stack.enter_context(patch.object(transport.time, "sleep"))
        stack.enter_context(patch.object(transport, "logger"))
        self.profile = new_profile("test", "responses", "https://example.com/v1", "selected")
        self.key = "fixture-key"
        self.models = [{"slug": "main", "visibility": "list", "priority": 0},
                       {"slug": "main--fast", "visibility": "list", "priority": 1},
                       {"slug": "selected", "visibility": "list", "priority": 2},
                       {"slug": "internal", "visibility": "hide", "priority": 3}]
        self.raw = json.dumps({"models": self.models}).encode()
        self.cache = transport.VerifiedDirectory(self.profile, self.key, "1.0")

    def load(self):
        return catalog.load_directory(self.profile, self.key, Path("cli"), for_launch=True)

    def test_single_compressed_response_for_picker_and_native_catalog(self):
        self.get.return_value = reply(gzip.compress(self.raw), "gzip")
        directory = self.load()
        self.assertEqual([name for name, _ in directory.candidates], ["main", "selected"])
        path, models = catalog.native_catalog(self.profile, directory.native_models, prefer_selected=True)
        self.assertEqual([m["slug"] for m in models], ["main", "selected", "internal"])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["models"], models)
        self.assertEqual(models[1]["priority"], -1)
        self.assertEqual(directory.native_models, self.models)
        self.get.assert_called_once()
        self.run_cli.assert_called_once()
        request = self.get.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.com/v1/models?client_version=1.0")
        self.assertEqual(request.get_header("Accept-encoding"), "gzip")
        self.assertFalse(self.cache.path.exists())

    def test_transient_transfer_retry_without_cache_is_bounded(self):
        self.get.side_effect = [reply(self.raw[:10], length=len(self.raw)), reply(self.raw)]
        self.assertFalse(self.load().cached)
        self.assertEqual(self.get.call_count, 2)
        self.get.reset_mock()
        self.get.side_effect = urllib.error.URLError(TimeoutError())
        with self.assertRaisesRegex(RuntimeError, "超时"):
            self.load()
        self.assertEqual(self.get.call_count, 2)

    def test_timeout_fallback_never_extends_cache_and_settings_require_live_data(self):
        self.cache.save(self.models)
        saved = self.cache.path.read_bytes()
        self.assertNotIn(self.key.encode(), saved)
        self.assertNotIn(self.profile.base_url.encode(), saved)
        self.get.side_effect = urllib.error.URLError(TimeoutError())
        directory = self.load()
        self.assertTrue(directory.cached)
        self.assertEqual(directory.native_models, self.models)
        self.get.assert_called_once()
        with patch.object(transport.time, "time", return_value=12345):
            directory.save_verified()
        self.assertEqual(self.cache.path.read_bytes(), saved)
        with self.assertRaisesRegex(RuntimeError, "超时"):
            catalog.list_models(self.profile, self.key, Path("cli"))

    def test_new_live_list_overrides_cached_visibility(self):
        self.cache.save(self.models)
        self.get.return_value = reply(json.dumps({"models": self.models[:1]}).encode())
        directory = self.load()
        self.assertFalse(directory.cached)
        self.assertEqual(directory.native_models, self.models[:1])
        self.assertEqual(self.cache.read(), self.models)
        directory.save_verified()
        self.assertEqual(self.cache.read(), self.models[:1])

    def test_cache_is_bound_to_credential_profile_endpoint_version_age_and_contents(self):
        with patch.object(transport.time, "time", return_value=100000):
            self.cache.save(self.models)
            self.assertEqual(self.cache.read(), self.models)
            other = new_profile("other", "responses", self.profile.base_url, "selected")
            for profile, key, ver in [(self.profile, "different", "1.0"), (other, self.key, "1.0"),
                    (dataclasses.replace(self.profile, base_url="https://other.example/v1"), self.key, "1.0"),
                    (self.profile, self.key, "2.0")]:
                self.assertIsNone(transport.VerifiedDirectory(profile, key, ver).read())
        for now in (99999, 100000 + 86400):
            with patch.object(transport.time, "time", return_value=now):
                self.assertIsNone(self.cache.read())
        self.cache.path.write_bytes(self.cache.path.read_bytes().replace(b"selected", b"tampered"))
        with patch.object(transport.time, "time", return_value=100001):
            self.assertIsNone(self.cache.read())

    def test_no_cache_or_retry_on_http_tls_and_invalid_data(self):
        for code in (301, 401, 403, 404, 429, 503):
            with self.subTest(status=code):
                self.cache.save(self.models)
                self.get.reset_mock()
                self.get.side_effect = urllib.error.HTTPError(self.profile.base_url, code, "fixture", {}, None)
                with self.assertRaisesRegex(RuntimeError, str(code)):
                    self.load()
                self.get.assert_called_once()
                if code in (401, 403, 404):
                    self.assertIsNone(self.cache.read())
        self.cache.save(self.models)
        self.get.reset_mock()
        self.get.side_effect = urllib.error.URLError(ssl.SSLCertVerificationError())
        with self.assertRaisesRegex(RuntimeError, "证书"):
            self.load()
        self.get.assert_called_once()
        self.get.side_effect = None
        for malformed in [reply(b"broken"), reply(b"not gzip", "gzip"), reply(b"{}", "unknown"),
                          reply(b"{}", length=transport.MAX_BYTES + 1),
                          reply(gzip.compress(b" " * (transport.MAX_BYTES + 1)), "gzip")]:
            self.get.reset_mock()
            self.get.return_value = malformed
            with self.assertRaisesRegex(RuntimeError, "格式无效"):
                self.load()
            self.get.assert_called_once()
