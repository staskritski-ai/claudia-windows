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
        self.assertEqual(status["version"], "2.1.2")
        self.assertIn("windows", status)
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

    def test_voice_language_follows_text(self):
        self.assertEqual(cb._detect_lang("Привет, как дела? Всё готово."), "ru")
        self.assertEqual(cb._detect_lang("Hello, the files are ready."), "en")
        self.assertEqual(cb._detect_lang("Hola, ¿qué tal? Los archivos están listos para el envío."), "es")
        self.assertEqual(cb._detect_lang("12345 ..."), "en")

    def test_whisper_source_prefers_bundled_model(self):
        with tempfile.TemporaryDirectory() as folder:
            os.environ["CLAUDIA_WHISPER_MODEL"] = folder
            try:
                self.assertEqual(cb._whisper_source(), "base")  # no model.bin yet
                open(os.path.join(folder, "model.bin"), "wb").close()
                self.assertEqual(cb._whisper_source(), folder)
            finally:
                del os.environ["CLAUDIA_WHISPER_MODEL"]

    def test_session_cost_adds_only_each_turns_part(self):
        cb.STATE["session_cost"] = 0.0
        cb.STATE["cli_cost_total"] = 0.0
        self.assertAlmostEqual(cb.apply_cli_cost(1.0), 1.0)   # first turn
        self.assertAlmostEqual(cb.apply_cli_cost(1.5), 0.5)   # running total grew by 0.5
        self.assertAlmostEqual(cb.apply_cli_cost(2.0), 0.5)
        self.assertAlmostEqual(cb.STATE["session_cost"], 2.0)  # not 1.0+1.5+2.0
        self.assertAlmostEqual(cb.apply_cli_cost(0.4), 0.4)   # CLI session restarted
        self.assertAlmostEqual(cb.STATE["session_cost"], 2.4)
        self.assertIsNone(cb.apply_cli_cost(None))

    def test_balance_shows_left_or_spent(self):
        left = cb.balance_from_payload({"data": {"usage": 3.5, "limit": 10.0, "limit_remaining": 6.5}})
        self.assertEqual((left["usage"], left["limit_remaining"]), (3.5, 6.5))
        spent = cb.balance_from_payload({"data": {"usage": 2.25, "limit": None, "limit_remaining": None}})
        self.assertIsNone(spent["limit_remaining"])
        self.assertEqual(spent["usage"], 2.25)

    def test_speech_text_uses_language_words(self):
        self.assertIn("link", cb._speech_text("see https://example.com now", "en"))
        self.assertIn("ссылка", cb._speech_text("смотри https://example.com", "ru"))
        self.assertNotIn("```", cb._speech_text("a ```code``` b", "es"))

    def test_git_blob_hash_matches_git(self):
        # "hello\n" has this well-known git blob id
        self.assertEqual(cb._git_blob_sha(b"hello\n"), "ce013625030ba8dba906f756967f9e9ca394464a")

    def test_catalog_loads_pinned_skills(self):
        catalog = cb.skill_catalog()
        self.assertTrue(catalog.get("commit"))
        self.assertGreater(len(catalog.get("skills", [])), 0)

    def _fake_skill(self, content: bytes):
        cb._catalog_cache = {"repo": "x/y", "commit": "abc", "skills": [{
            "name": "demo-skill", "description": "demo",
            "files": [{"path": "SKILL.md", "sha": cb._git_blob_sha(content), "size": len(content)}]}]}
        return content

    def test_install_and_remove_skill(self):
        content = self._fake_skill(b"---\nname: demo-skill\n---\nhello\n")
        original = cb._download
        cb._download = lambda repo_path: content
        try:
            cb.install_skill("demo-skill")
            self.assertTrue((cb._user_skills_root() / "demo-skill" / "SKILL.md").is_file())
            self.assertTrue([e for e in self.events if e["event"] == "skill_result"][-1]["ok"])
            cb.remove_skill("demo-skill")
            self.assertFalse((cb._user_skills_root() / "demo-skill").exists())
        finally:
            cb._download = original
            cb._catalog_cache = None

    def test_tampered_download_is_refused(self):
        self._fake_skill(b"---\nname: demo-skill\n---\nhello\n")
        original = cb._download
        cb._download = lambda repo_path: b"malicious instructions\n"
        try:
            cb.install_skill("demo-skill")
            self.assertFalse((cb._user_skills_root() / "demo-skill").exists())
            self.assertFalse([e for e in self.events if e["event"] == "skill_result"][-1]["ok"])
        finally:
            cb._download = original
            cb._catalog_cache = None

    def test_remove_rejects_path_traversal(self):
        cb.remove_skill("../../etc")
        self.assertFalse([e for e in self.events if e["event"] == "skill_result"][-1]["ok"])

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


class SessionSummaryTests(unittest.TestCase):
    def test_summary_is_put_before_the_new_request(self):
        text = cb.with_summary("Поправь смету", "Сделали отмостку 75 пм.")
        self.assertTrue(text.startswith("Сводка предыдущей сессии"))
        self.assertIn("Сделали отмостку 75 пм.", text)
        self.assertTrue(text.endswith("Новый запрос:\nПоправь смету"))

    def test_summary_is_read_from_claude_json_result(self):
        import subprocess
        from unittest import mock
        fake = subprocess.CompletedProcess(
            args=[], returncode=0, stderr="",
            stdout=json.dumps({"result": "Сводка: отмостка.", "is_error": False, "total_cost_usd": 0.0123}))
        with mock.patch.object(cb, "_find_cli", return_value="/bin/echo"), \
             mock.patch.object(cb.subprocess, "run", return_value=fake) as run:
            text, cost = cb.summarize_session("sid-1", "anthropic/claude-haiku-5.5", "/tmp", "sk-or-test")
        self.assertEqual(text, "Сводка: отмостка.")
        self.assertAlmostEqual(cost, 0.0123)
        command = run.call_args.args[0]
        self.assertIn("plan", command)          # no tools while summarising
        self.assertIn("sid-1", command)         # resumes the session being compacted

    def test_empty_or_failed_summary_is_an_error(self):
        import subprocess
        from unittest import mock
        empty = subprocess.CompletedProcess(args=[], returncode=0, stderr="",
                                            stdout=json.dumps({"result": "  ", "is_error": False}))
        with mock.patch.object(cb, "_find_cli", return_value="/bin/echo"), \
             mock.patch.object(cb.subprocess, "run", return_value=empty):
            with self.assertRaises(RuntimeError):
                cb.summarize_session("sid-1", "m", "/tmp", "sk-or-test")

    def test_compact_without_a_session_says_so(self):
        events = []
        original_emit = cb.emit
        cb.emit = lambda event, **data: events.append((event, data))
        try:
            with cb._state_lock:
                cb.STATE["session_id"] = None
            cb.compact_session()
        finally:
            cb.emit = original_emit
        self.assertEqual(events[0][0], "error")
        self.assertIn("нечего", events[0][1]["message"])


class AutoCompactTests(unittest.TestCase):
    def test_threshold_is_fifteen_requests_in_a_session(self):
        self.assertFalse(cb.should_auto_compact({"session_id": "s", "session_requests": 14}))
        self.assertTrue(cb.should_auto_compact({"session_id": "s", "session_requests": 15}))
        self.assertFalse(cb.should_auto_compact({"session_id": None, "session_requests": 41}))

    def test_summary_file_is_written_with_front_matter(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = cb.SUMMARY_DIR
            cb.SUMMARY_DIR = pathlib.Path(tmp) / "summaries"
            try:
                path = cb.save_summary_file("Сделали отмостку.", "/tmp/work", "anthropic/claude-haiku-5.5", 15)
                body = path.read_text(encoding="utf-8")
            finally:
                cb.SUMMARY_DIR = original
        self.assertTrue(path.name.endswith("-15req.md"))
        self.assertIn("kind: session-summary", body)
        self.assertIn("requests: 15", body)
        self.assertTrue(body.rstrip().endswith("Сделали отмостку."))

    def test_auto_compaction_is_quiet_and_keeps_the_summary(self):
        from unittest import mock
        events = []
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(cb, "SUMMARY_DIR", pathlib.Path(tmp) / "summaries"), \
             mock.patch.object(cb, "summarize_session", return_value=("Сводка 15 запросов.", None)), \
             mock.patch.object(cb, "read_key", return_value="sk-or-test"), \
             mock.patch.object(cb, "emit", side_effect=lambda event, **data: events.append(event)):
            with cb._state_lock:
                cb.STATE.update({"session_id": "s-1", "session_requests": 15, "summary": ""})
            ok = cb.compact_session(auto=True)
            with cb._state_lock:
                summary, session = cb.STATE["summary"], cb.STATE["session_id"]
        self.assertTrue(ok)
        self.assertEqual(summary, "Сводка 15 запросов.")
        self.assertIsNone(session)
        self.assertNotIn("done", events)  # the message that follows reports its own 'done'


class TurnOrderTests(unittest.TestCase):
    def test_turns_do_not_overlap(self):
        import threading
        import time
        order = []

        def slow(name):
            order.append(f"{name}-start")
            time.sleep(0.05)
            order.append(f"{name}-end")

        threads = [threading.Thread(target=cb._in_turn, args=(slow, name)) for name in ("compact", "message")]
        for thread in threads:
            thread.start()
            time.sleep(0.01)
        for thread in threads:
            thread.join()
        self.assertEqual(order[0].split("-")[0], order[1].split("-")[0])  # the first one finishes first
        self.assertEqual(order[1], order[0].replace("start", "end"))
