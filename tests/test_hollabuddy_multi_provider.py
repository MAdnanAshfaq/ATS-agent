import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolation  # noqa: F401  (keeps tests off the real DB cache and data/ files)
import unittest
from unittest.mock import patch

import llm_providers
from hollabuddy import chat_with_hollabuddy


class TestHollaBuddyMultiProvider(unittest.TestCase):
    """HollaBuddy must use whichever provider the user configured, not only Gemini."""

    def test_openai_only_user_gets_reply(self):
        settings = {
            "LLM_KEYS": [{"provider": "openai", "key": "sk-test-openai-key-123456",
                          "label": "", "base_url": "", "model": ""}],
            "ACTIVE_LLM_PROVIDER": "openai",
        }
        calls = []

        def fake_openai(self, model, messages, cfg):
            calls.append((self.provider, model))
            return llm_providers._Resp("Hi from OpenAI")

        with patch.object(llm_providers._CompatModels, "_openai", fake_openai):
            res = chat_with_hollabuddy(message="hello", user_settings=settings)

        self.assertNotEqual(res.get("error_code"), "no_api_key", res.get("reply"))
        self.assertEqual(res["reply"], "Hi from OpenAI")
        self.assertEqual(calls[0][0], "openai")
        self.assertIn(calls[0][1], llm_providers.PROVIDERS["openai"]["models"])

    def test_no_keys_message_is_provider_neutral(self):
        with patch("gemini_client._load_entries", return_value=[]):
            res = chat_with_hollabuddy(message="hello", user_settings={})
        self.assertEqual(res.get("error_code"), "no_api_key")
        self.assertNotIn("Gemini API key", res["reply"])


if __name__ == "__main__":
    unittest.main()
