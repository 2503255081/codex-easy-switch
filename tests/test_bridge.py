import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from codex_provider_launcher.bridge import rewrite


class BridgeTests(unittest.TestCase):
    def test_resume_routes_without_changing_text(self):
        original = {"id": 12, "method": "thread/resume", "params": {"threadId": "fixture", "modelProvider": "old", "config": {"model_provider": "old"}}}
        result = json.loads(rewrite((json.dumps(original) + "\n").encode(), "launcher_custom"))
        self.assertEqual(result["params"]["modelProvider"], "launcher_custom")
        self.assertEqual(result["params"]["config"]["model_provider"], "launcher_custom")
        self.assertEqual(result["params"]["threadId"], "fixture")

    def test_other_messages_unchanged(self):
        original = b'{"method":"anything","params":{"modelProvider":"old"}}\n'
        self.assertEqual(rewrite(original, "launcher_custom"), original)

    def test_deepseek_overrides_old_thread_and_turn_models(self):
        for method in ("thread/start", "thread/resume", "thread/fork", "turn/start"):
            original = {"id": 1, "method": method, "params": {"model": "gpt-6.1-sol", "config": {"model": "old"}}}
            result = json.loads(rewrite((json.dumps(original) + "\n").encode(), "launcher_custom", "deepseek-flash"))
            self.assertEqual(result["params"]["model"], "deepseek-flash")
            self.assertEqual(result["params"]["config"]["model"], "deepseek-flash")
            if method != "turn/start":
                self.assertEqual(result["params"]["modelProvider"], "launcher_custom")

    def test_personal_and_relay_do_not_override_turn_model(self):
        line = b'{"method":"turn/start","params":{"model":"example"}}\n'
        with patch.dict("os.environ", {"CODEX_SWITCH_LAST_MODEL_FILE": ""}):
            self.assertEqual(rewrite(line, "launcher_custom"), line)
            self.assertEqual(rewrite(line, "openai"), line)

    def test_only_submitted_relay_turns_update_last_model(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "last.txt"
            path.write_text("saved", encoding="utf-8")
            resume = b'{"method":"thread/resume","params":{"model":"default"}}\n'
            turn = b'{"method":"turn/start","params":{"model":"default","collaborationMode":{"settings":{"model":"chosen"}}}}\n'
            with patch.dict("os.environ", {"CODEX_SWITCH_LAST_MODEL_FILE": str(path)}):
                rewrite(resume, "launcher_custom")
                rewrite(turn, "openai")
                self.assertEqual(path.read_text(encoding="utf-8"), "saved")
                self.assertEqual(rewrite(turn, "launcher_custom"), turn)
                rewrite(resume, "launcher_custom")
                self.assertEqual(path.read_text(encoding="utf-8"), "chosen")

    def test_deepseek_preserves_pro_and_effort_and_model_less_turn(self):
        for method in ("thread/start", "thread/resume", "thread/fork", "turn/start"):
            message = {"method": method, "params": {"model": "deepseek-v4-pro", "effort": "max", "config": {"model": "old"}}}
            result = json.loads(rewrite(json.dumps(message).encode(), "launcher_custom", "deepseek-flash"))
            self.assertEqual(result["params"]["model"], "deepseek-v4-pro")
            self.assertEqual(result["params"]["config"]["model"], "deepseek-v4-pro")
            self.assertEqual(result["params"]["effort"], "max")
        result = json.loads(rewrite(b'{"method":"turn/start","params":{"effort":"high"}}', "launcher_custom", "deepseek-flash"))
        self.assertNotIn("model", result["params"])
