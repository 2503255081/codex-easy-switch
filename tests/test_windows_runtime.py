import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_provider_launcher import platforms


@unittest.skipUnless(os.name == "nt", "Windows package discovery")
class WindowsRuntimeTests(unittest.TestCase):
    def test_store_update_uses_bundled_cli_until_matching_cache_is_created(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); package = root / "package"
            bundled = package / "app/resources/codex.exe"
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(b"current official cli")
            app = package / "app/ChatGPT.exe"; app.write_bytes(b"app")
            stale = root / "OpenAI/Codex/bin/old/codex.exe"
            stale.parent.mkdir(parents=True); stale.write_bytes(b"old cli")
            with patch.dict(os.environ, {"LOCALAPPDATA": str(root)}), patch.object(
                platforms.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=str(package))
            ):
                self.assertEqual(platforms.windows_runtime(), (app, bundled, app))
                cached = stale.parent.parent / "new/codex.exe"
                cached.parent.mkdir(); cached.write_bytes(bundled.read_bytes())
                self.assertEqual(platforms.windows_runtime(), (app, cached, app))

    def test_incomplete_official_package_still_fails(self):
        with tempfile.TemporaryDirectory() as d, patch.object(
            platforms.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=d)
        ):
            with self.assertRaisesRegex(RuntimeError, "不完整"):
                platforms.windows_runtime()

    def test_package_identity_uses_only_main_execution_alias(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"LOCALAPPDATA": d}):
            package = Path(d) / "OpenAI.Codex_1_x64__publisher"
            package.mkdir()
            desktop = package / "app/ChatGPT.exe"
            manifest = package / "AppxManifest.xml"
            manifest.write_text('<Package xmlns="urn:app" xmlns:a="urn:alias"><Applications>'
                                '<Application Id="Skydive"><a:ExecutionAlias Alias="other.exe"/></Application>'
                                '<Application Id="App"><a:ExecutionAlias Alias="chatgpt-desktop.exe"/></Application>'
                                '</Applications></Package>')
            expected = Path(d) / "Microsoft/WindowsApps/OpenAI.Codex_publisher/chatgpt-desktop.exe"
            with self.assertRaises(RuntimeError):
                platforms.windows_app_entry(package, desktop)
            expected.parent.mkdir(parents=True)
            expected.write_bytes(b"not an alias")
            with self.assertRaises(RuntimeError):
                platforms.windows_app_entry(package, desktop)
            with patch.object(Path, "lstat", return_value=SimpleNamespace(st_reparse_tag=0x8000001B)):
                self.assertEqual(platforms.windows_app_entry(package, desktop), expected)
            manifest.write_text('<Package><Applications><Application Id="App"/></Applications></Package>')
            self.assertEqual(platforms.windows_app_entry(package, desktop), desktop)
