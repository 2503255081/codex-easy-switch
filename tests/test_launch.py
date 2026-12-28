import os
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tomlkit
from codex_provider_launcher import launch
from codex_provider_launcher.catalog import ModelDirectory
from codex_provider_launcher.profiles import new_profile


@unittest.skipUnless(os.name == "nt", "desktop launch orchestration mock currently covers Windows")
class LaunchTests(unittest.TestCase):
    def test_native_relay_verifies_before_save_then_uses_same_route_on_timeout(self):
        from contextlib import ExitStack
        from types import SimpleNamespace
        import io
        from codex_provider_launcher import catalog, config, model_directory
        with tempfile.TemporaryDirectory() as d, ExitStack() as stack:
            root = Path(d)
            home, data = root / "home", root / "data"
            home.mkdir()
            original = b'model="personal"\n'
            path = home / "config.toml"
            path.write_bytes(original)
            profile = new_profile("fixture", "responses", "https://example.com/v1", "last")
            last = data / "last-models" / (profile.id + ".txt")
            last.parent.mkdir(parents=True)
            last.write_text("model-b")
            stack.enter_context(patch.dict(os.environ, {"CODEX_HOME": str(home)}))
            for mod in (launch, config, catalog, model_directory):
                stack.enter_context(patch.object(mod, "data_dir", return_value=data))
            for name, value in {"is_desktop_running": False, "windows_runtime": (root / "app", root / "cli", root / "ChatGPT.exe"),
                                "ensure_windows_bridge": root / "bridge"}.items():
                stack.enter_context(patch.object(launch, name, return_value=value))
            stack.enter_context(patch.object(launch.CredentialStore, "get", return_value="fixture-key"))
            stack.enter_context(patch.object(launch.subprocess, "run",
                return_value=SimpleNamespace(returncode=0, stdout="codex-cli 1.0")))
            child = stack.enter_context(patch.object(launch.subprocess, "Popen"))
            validate = stack.enter_context(patch.object(launch, "validate"))
            get = stack.enter_context(patch.object(model_directory, "build_api_opener")).return_value.open
            models = [{"slug": "model-a", "visibility": "list", "priority": 0},
                      {"slug": "model-b", "visibility": "list", "priority": 1},
                      {"slug": "hidden", "visibility": "hide", "priority": 2}]
            def reply():
                f = io.BytesIO(json.dumps({"models": models}).encode())
                f.headers = {}
                return f
            get.side_effect = [reply(), reply(), TimeoutError()]
            validate.return_value = {3: {"data": []}}
            with self.assertRaisesRegex(ValueError, "不一致"):
                launch.launch(profile, "", "", "")
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse((data / "model-cache").exists())
            child.assert_not_called()
            validate.return_value = {3: {"data": [{"id": m["slug"], "hidden": m["visibility"] != "list"} for m in models]}}
            notices = []
            launch.launch(profile, "", "", "", notice=notices.append)
            self.assertEqual(notices, [])
            self.assertEqual(len(list((data / "model-cache").glob("*.json"))), 1)
            launch.launch(profile, "", "", "", notice=notices.append)
            self.assertEqual(len(notices), 1)
            self.assertEqual(get.call_count, 3)
            self.assertEqual(validate.call_count, 3)
            self.assertEqual(child.call_count, 2)
            doc = tomlkit.parse(path.read_text("utf-8"))
            self.assertEqual((doc["model_provider"], doc["model"]), ("launcher_custom", "model-b"))
            self.assertEqual(doc["model_providers"]["launcher_custom"]["base_url"], profile.base_url)
            self.assertEqual(child.call_args.kwargs["env"]["CODEX_LAUNCHER_API_KEY"], "fixture-key")

    def test_automatic_model_does_not_pick_non_chat_endpoints(self):
        candidates = [("omni-moderation-2024-09-26", {}), ("text-embedding-3-small", {}),
                      ("gpt-audio", {}), ("gpt-chat", {})]
        self.assertEqual(launch.default_model(candidates), "gpt-chat")
        with self.assertRaises(ValueError):
            launch.default_model(candidates[:3])

    def test_desktop_launch_failure_restores_config_and_chat_routes(self):
        from contextlib import ExitStack
        from test_history import fixture, routes
        with tempfile.TemporaryDirectory() as d, ExitStack() as stack:
            root=Path(d);db=fixture(root);before=routes(db)
            config=root/'config.toml';original=b'model_provider="openai"\nmodel="personal-model"\n'
            config.write_bytes(original)
            from test_desktop_state import fixture as view_fixture
            view_path = root / '.codex-global-state.json'
            original_view = json.dumps(view_fixture()).encode()
            view_path.write_bytes(original_view)
            profile=new_profile('fixture','responses','https://example.com/v1','relay-model')
            stack.enter_context(patch.dict(os.environ, {'CODEX_HOME':str(root)}))
            for name,value in {'is_desktop_running':False,'windows_runtime':(root/'app',root/'cli',root/'app'),
                               'ensure_windows_bridge':root/'bridge','data_dir':root/'data','validate':{}}.items():
                stack.enter_context(patch.object(launch,name,return_value=value))
            stack.enter_context(patch.object(launch,'load_directory',return_value=ModelDirectory([('relay-model',{})])))
            stack.enter_context(patch.object(launch.CredentialStore,'get',return_value='fixture-key'))
            stack.enter_context(patch.object(launch.subprocess,'Popen',side_effect=OSError('fixture launch failure')))
            with self.assertRaises(OSError):launch.launch(profile,'','','')
            self.assertEqual(config.read_bytes(),original)
            self.assertEqual(routes(db),before)
            self.assertEqual(view_path.read_bytes(), original_view)
            self.assertFalse((root / '.codex-easy-switch-personal-view.json').exists())

    def test_quota_display_uses_local_credential_boundary_and_preserves_login(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as d, ExitStack() as stack:
            root = Path(d)
            config = root / "config.toml"
            config.write_text('model="personal-model"\n[projects."c:/fixture"]\ntrust_level="trusted"\n')
            auth = root / "auth.json"
            original_auth = json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "fixture"}}).encode()
            auth.write_bytes(original_auth)
            profile = new_profile("DeepSeek", "deepseek", "https://api.deepseek.com", "deepseek-flash")
            profile.quota_compatibility = True
            stack.enter_context(patch.dict(os.environ, {"CODEX_HOME": str(root)}))
            for name, value in {"is_desktop_running": False, "windows_runtime": (root / "app", root / "cli", root / "ChatGPT.exe"),
                                "ensure_windows_bridge": root / "bridge", "data_dir": root / "data",
                                "deepseek_catalog": (root / "data" / "catalogs" / "catalog-fixture.json", None), "validate": {}}.items():
                stack.enter_context(patch.object(launch, name, return_value=value))
            stack.enter_context(patch("codex_provider_launcher.config.data_dir", return_value=root / "data"))
            stack.enter_context(patch.object(launch.CredentialStore, "get", return_value="fixture-key"))
            view = stack.enter_context(patch.object(launch, "prepare_view", return_value=None))
            popen = stack.enter_context(patch.object(launch.subprocess, "Popen"))
            _, relay = launch.launch(profile, "", "", "")
            stack.callback(relay.__exit__, None, None, None)
            doc = tomlkit.parse(config.read_text())
            entry = doc["model_providers"]["launcher_custom"]
            self.assertTrue(entry["requires_openai_auth"])
            self.assertTrue(entry["base_url"].startswith("http://127.0.0.1:"))
            self.assertFalse(entry["supports_websockets"])
            self.assertEqual(doc["model_providers"]["launcher_custom"]["env_key"], "CODEX_LAUNCHER_API_KEY")
            self.assertNotEqual(popen.call_args.kwargs["env"]["CODEX_LAUNCHER_API_KEY"], "fixture-key")
            self.assertEqual(auth.read_bytes(), original_auth)
            self.assertFalse(view.call_args.kwargs["api"])
            launch.launch(None, "", "", "")
            self.assertEqual(tomlkit.parse(config.read_text())["projects"]["c:/fixture"]["trust_level"], "trusted")
            self.assertEqual(auth.read_bytes(), original_auth)

    def test_personal_login_detection_handles_missing_and_api_key_only(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertFalse(launch.has_personal_auth(root))
            path = root / "auth.json"
            path.write_text(json.dumps({"auth_mode": "apikey"}))
            self.assertFalse(launch.has_personal_auth(root))
            path.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "fixture"}}))
            self.assertTrue(launch.has_personal_auth(root))

    def test_personal_relay_roundtrip_preserves_auth_and_projects(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            home, data = root / "codex", root / "data"
            home.mkdir()
            config = home / "config.toml"
            auth = home / "auth.json"
            auth.write_bytes(b'fixture-only-auth')
            config.write_text('model_provider="openai"\nmodel="personal-model"\n[projects."c:/fixture"]\ntrust_level="trusted"\n')
            profile = new_profile("fixture", "responses", "https://example.com/v1", "relay-model")
            captured = []
            def fake_popen(command, **kwargs):
                captured.append(kwargs["env"])
                return object()
            with patch.dict(os.environ, {"CODEX_HOME": str(home)}), \
                 patch.object(launch, "is_desktop_running", return_value=False), \
                 patch.object(launch, "windows_runtime", return_value=(root / "desktop.exe", root / "cli.exe", root / "desktop.exe")), \
                 patch.object(launch, "ensure_windows_bridge", return_value=root / "bridge.exe"), \
                 patch.object(launch, "data_dir", return_value=data), \
                 patch.object(launch, "validate"), \
                 patch.object(launch, "load_directory", return_value=ModelDirectory([("relay-model", {})])), \
                 patch.object(launch.CredentialStore, "get", return_value="fixture-only-key"), \
                 patch.object(launch.subprocess, "Popen", side_effect=fake_popen):
                launch.launch(profile, "", "", "")
                custom = tomlkit.parse(config.read_text())
                self.assertEqual(custom["model_provider"], "launcher_custom")
                self.assertEqual(captured[-1]["CODEX_LAUNCHER_API_KEY"], "fixture-only-key")
                launch.launch(None, "", "", "")
                personal = tomlkit.parse(config.read_text())
                self.assertEqual(personal["model_provider"], "openai")
                self.assertEqual(personal["model"], "personal-model")
                self.assertNotIn("CODEX_LAUNCHER_API_KEY", captured[-1])
                self.assertEqual(personal["projects"]["c:/fixture"]["trust_level"], "trusted")
                self.assertEqual(auth.read_bytes(), b'fixture-only-auth')

    def test_doubao_launch_preserves_allowed_models(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as d, ExitStack() as stack:
            root = Path(d)
            (root / "config.toml").write_text('model="personal-model"\n')
            profile = new_profile("豆包", "fixed_responses", "https://example.com/v1", "doubao-a")
            profile.models = ["doubao-a", "doubao-b"]
            stack.enter_context(patch.dict(os.environ, {"CODEX_HOME": str(root)}))
            for name, value in {"is_desktop_running": False, "windows_runtime": (root / "app", root / "cli", root / "ChatGPT.exe"),
                                "ensure_windows_bridge": root / "bridge", "data_dir": root / "data",
                                "fixed_catalog": (root / "catalog.json", None), "validate": {}}.items():
                stack.enter_context(patch.object(launch, name, return_value=value))
            stack.enter_context(patch.object(launch.CredentialStore, "get", return_value="fixture-key"))
            popen = stack.enter_context(patch.object(launch.subprocess, "Popen"))
            launch.launch(profile, "", "", "")
            env = popen.call_args.kwargs["env"]
            self.assertEqual(popen.call_args.args[0], [str(root / "ChatGPT.exe")])
            self.assertEqual(popen.call_args.kwargs["executable"], str(root / "app"))
            self.assertEqual(env["CODEX_SWITCH_FIXED_MODEL"], "doubao-a")
            self.assertEqual(json.loads(env["CODEX_SWITCH_ALLOWED_MODELS"]), ["doubao-a", "doubao-b"])

    def test_deepseek_pro_default_keeps_both_models_selectable(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as d, ExitStack() as stack:
            root = Path(d)
            (root / "config.toml").write_text('model="personal-model"\n')
            profile = new_profile("DeepSeek", "deepseek", "https://api.deepseek.com", "deepseek-v4-pro")
            stack.enter_context(patch.dict(os.environ, {"CODEX_HOME": str(root)}))
            for name, value in {"is_desktop_running": False, "windows_runtime": (root / "app", root / "cli", root / "ChatGPT.exe"),
                                "ensure_windows_bridge": root / "bridge", "data_dir": root / "data",
                                "deepseek_catalog": (root / "catalog.json", None), "validate": {}}.items():
                stack.enter_context(patch.object(launch, name, return_value=value))
            stack.enter_context(patch.object(launch.CredentialStore, "get", return_value="fixture-key"))
            popen = stack.enter_context(patch.object(launch.subprocess, "Popen"))
            launch.launch(profile, "", "", "")
            env = popen.call_args.kwargs["env"]
            self.assertEqual(env["CODEX_SWITCH_FIXED_MODEL"], "deepseek-v4-pro")
            self.assertEqual(json.loads(env["CODEX_SWITCH_ALLOWED_MODELS"]), ["deepseek-flash", "deepseek-v4-pro"])
            self.assertEqual(tomlkit.parse((root / "config.toml").read_text())["model"], "deepseek-v4-pro")

    def test_legacy_deepseek_uses_native_api_without_chat_adapter(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as d, ExitStack() as stack:
            root = Path(d)
            (root / "config.toml").write_text('model="personal-model"\n')
            legacy = new_profile("DeepSeek", "deepseek", "https://api.deepseek.com", "deepseek-chat")
            stack.enter_context(patch.dict(os.environ, {"CODEX_HOME": str(root)}))
            for name, value in {"is_desktop_running": False, "windows_runtime": (root / "app", root / "cli", root / "ChatGPT.exe"),
                                "ensure_windows_bridge": root / "bridge", "data_dir": root / "data",
                                "deepseek_catalog": (root / "catalog.json", None), "validate": {}}.items():
                stack.enter_context(patch.object(launch, name, return_value=value))
            stack.enter_context(patch.object(launch.CredentialStore, "get", return_value="fixture-key"))
            chat = stack.enter_context(patch.object(launch, "ChatAdapter"))
            popen = stack.enter_context(patch.object(launch.subprocess, "Popen"))
            _, adapter = launch.launch(legacy, "", "", "")
            chat.assert_not_called()
            self.assertIsNone(adapter)
            config = tomlkit.parse((root / "config.toml").read_text())
            self.assertEqual(config["model"], "deepseek-flash")
            self.assertTrue(set(("none", "low", "high", "max")).issubset(config["desktop"]["enabled-reasoning-efforts"]))
            provider = config["model_providers"]["launcher_custom"]
            self.assertEqual(provider["base_url"], "https://api.deepseek.com")
            self.assertEqual(provider["wire_api"], "responses")
            self.assertEqual(popen.call_args.kwargs["env"]["CODEX_LAUNCHER_API_KEY"], "fixture-key")
            self.assertEqual(popen.call_args.kwargs["env"]["CODEX_SWITCH_FIXED_MODEL"], "deepseek-flash")

    def test_relay_remembers_only_available_last_model(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as d, ExitStack() as stack:
            root = Path(d)
            (root / "config.toml").write_text('model="personal-model"\nmodel_reasoning_effort="low"\n')
            profile = new_profile("relay", "responses", "https://example.com/v1", "last")
            profile.reasoning_effort = "high"
            saved = root / "data" / "last-models" / (profile.id + ".txt")
            saved.parent.mkdir(parents=True)
            saved.write_text("model-b", encoding="utf-8")
            stack.enter_context(patch.dict(os.environ, {"CODEX_HOME": str(root)}))
            for name, value in {"is_desktop_running": False, "windows_runtime": (root / "app", root / "cli", root / "ChatGPT.exe"),
                                "ensure_windows_bridge": root / "bridge", "data_dir": root / "data", "validate": {}}.items():
                stack.enter_context(patch.object(launch, name, return_value=value))
            stack.enter_context(patch.object(launch.CredentialStore, "get", return_value="fixture-key"))
            stack.enter_context(patch.object(launch, "load_directory", return_value=ModelDirectory([("model-a", {"is_default": True}), ("model-b", {})])))
            popen = stack.enter_context(patch.object(launch.subprocess, "Popen"))
            launch.launch(profile, "", "", "")
            config = tomlkit.parse((root / "config.toml").read_text())
            self.assertEqual((config["model"], config["model_reasoning_effort"]), ("model-b", "high"))
            self.assertEqual(popen.call_args.kwargs["env"]["CODEX_SWITCH_LAST_MODEL_FILE"], str(saved))
            launch.launch(None, "", "", "")
            config = tomlkit.parse((root / "config.toml").read_text())
            self.assertEqual((config["model"], config["model_reasoning_effort"]), ("personal-model", "low"))
