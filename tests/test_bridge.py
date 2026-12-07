"""Smoke tests for the bridge. Run: python -m unittest discover -s tests -v"""
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_bridge():
    # Keep state files out of the real home directory.
    os.environ["HOME"] = tempfile.mkdtemp(prefix="claudia-test-")
    os.environ["USERPROFILE"] = os.environ["HOME"]
    spec = importlib.util.spec_from_file_location("claudia_bridge", ROOT / "claudia_bridge.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cb = load_bridge()


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        cb.EVENT_SINK = lambda line: self.events.append(json.loads(line))

    def tearDown(self):
        cb.EVENT_SINK = None

    def test_status_reports_version_and_cli(self):
        cb.handle({"type": "status"})
        status = [e for e in self.events if e["event"] == "status"][-1]
        self.assertEqual(status["version"], "2.0")
        self.assertIn("cli_found", status)
        self.assertIn("key_configured", status)

    def test_invalid_key_is_rejected_without_touching_store(self):
        cb.handle({"type": "save_key", "key": "not a key"})
        result = [e for e in self.events if e["event"] == "key_saved"][-1]
        self.assertFalse(result["ok"])

    def test_missing_cli_gives_install_hint(self):
        original = cb._find_cli
        cb._find_cli = lambda: None
        try:
            cb.run_claude("привет", [])
        finally:
            cb._find_cli = original
        errors = [e for e in self.events if e["event"] == "error"]
        self.assertTrue(errors and "Claude Code CLI" in errors[-1]["message"])

    def test_skills_are_listed_from_frontmatter(self):
        folder = cb.HOME / ".claude" / "skills" / "demo"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text('---\nname: demo-skill\ndescription: "Проверка навыка"\n---\nbody', encoding="utf-8")
        names = {skill["name"]: skill["description"] for skill in cb.list_skills()}
        self.assertEqual(names.get("demo-skill"), "Проверка навыка")

    def test_unknown_skill_is_rejected(self):
        cb.handle({"type": "set", "skill": "no-such-skill"})
        self.assertIsNone(cb.STATE.get("skill"))
        self.assertTrue(any(e["event"] == "error" for e in self.events))

    @unittest.skipUnless(sys.platform == "win32", "Windows Credential Manager only")
    def test_windows_key_roundtrip(self):
        import keyring
        test_key = "sk-or-test-roundtrip-0000"
        try:
            cb.handle({"type": "save_key", "key": test_key})
            self.assertTrue([e for e in self.events if e["event"] == "key_saved"][-1]["ok"])
            self.assertEqual(cb.read_key(), test_key)
        finally:
            try:
                keyring.delete_password(cb.KEYCHAIN_SERVICE, cb._account())
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    unittest.main()
