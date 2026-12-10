"""Routing tests for quick questions. Run: python -m unittest discover -s tests -v"""
import unittest

from test_bridge import load_bridge

bridge = load_bridge()


def entry(model_id, prompt, completion, output=("text",), context=1000):
    return {
        "id": model_id, "name": model_id, "architecture": {"output_modalities": list(output)},
        "pricing": {"prompt": prompt, "completion": completion}, "context_length": context,
        "supported_parameters": [],
    }


class QuickIntentTests(unittest.TestCase):
    def test_weather_place_is_extracted(self):
        self.assertEqual(bridge.quick_intent("погода в Таррагоне"), ("weather", "Таррагоне"))
        self.assertEqual(bridge.quick_intent("какая погода завтра в Барселоне?"), ("weather", "Барселоне"))

    def test_weather_without_place_stays_weather(self):
        self.assertEqual(bridge.quick_intent("погода"), ("weather", ""))

    def test_news_goes_to_web_route(self):
        self.assertEqual(bridge.quick_intent("новости про Испанию")[0], "web")

    def test_plain_question_goes_to_chat(self):
        self.assertEqual(bridge.quick_intent("сколько будет 2+2")[0], "chat")

    def test_coding_and_long_tasks_are_serious(self):
        self.assertEqual(bridge.quick_intent("почему падает функция на python")[0], "serious")
        self.assertEqual(bridge.quick_intent("x" * 501)[0], "serious")


class FreeModelSelectionTests(unittest.TestCase):
    def setUp(self):
        self._saved_catalog = bridge._catalog
        self._saved_stale = bridge._catalog_is_stale
        self._saved_pin = bridge.STATE.get("quick_model")
        bridge._catalog_is_stale = lambda: False  # no network in tests
        bridge._catalog = bridge._normalize_catalog([
            entry("anthropic/claude-haiku-5.5", "0.0000001", "0.0000005"),
            entry("meta/muse-ember-1.1:free", "0", "0", context=1048576),
            entry("google/gemma-4-31b-it:free", "0", "0", context=262144),
            entry("google/lyria-3-clip-preview", "0", "0", output=("text", "audio")),
            entry("openrouter/free", "0", "0", context=200000),
        ])

    def tearDown(self):
        bridge._catalog = self._saved_catalog
        bridge._catalog_is_stale = self._saved_stale
        bridge.STATE["quick_model"] = self._saved_pin or "auto"

    def test_only_free_text_models_and_router_first(self):
        ids = [m["id"] for m in bridge.free_text_models()]
        self.assertEqual(ids[0], "openrouter/free")
        self.assertNotIn("anthropic/claude-haiku-5.5", ids)
        self.assertNotIn("google/lyria-3-clip-preview", ids)

    def test_pinned_free_model_is_tried_first(self):
        bridge.STATE["quick_model"] = "google/gemma-4-31b-it:free"
        self.assertEqual(bridge.quick_candidates()[0], "google/gemma-4-31b-it:free")

    def test_paid_pin_is_ignored(self):
        bridge.STATE["quick_model"] = "anthropic/claude-haiku-5.5"
        self.assertTrue(all(i.endswith(":free") or i == "openrouter/free" for i in bridge.quick_candidates()))


if __name__ == "__main__":
    unittest.main()
