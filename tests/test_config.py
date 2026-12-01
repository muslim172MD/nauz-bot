import unittest
from unittest.mock import patch

import nauz_bot


class ConfigurationTests(unittest.TestCase):
    def test_requires_all_credentials_and_explicit_model(self):
        with patch.multiple(
            nauz_bot,
            TELEGRAM_TOKEN="",
            ANTHROPIC_API_KEY="",
            ANTHROPIC_MODEL="",
            SAVE_DIALOGS=False,
        ):
            with self.assertRaisesRegex(RuntimeError, "TELEGRAM_TOKEN"):
                nauz_bot.validate_config()

    def test_accepts_explicit_configuration(self):
        with patch.multiple(
            nauz_bot,
            TELEGRAM_TOKEN="telegram-placeholder",
            ANTHROPIC_API_KEY="anthropic-placeholder",
            ANTHROPIC_MODEL="approved-model-id",
            SAVE_DIALOGS=False,
        ):
            nauz_bot.validate_config()

    def test_rejects_legacy_unsafe_transcript_storage(self):
        with patch.multiple(
            nauz_bot,
            TELEGRAM_TOKEN="telegram-placeholder",
            ANTHROPIC_API_KEY="anthropic-placeholder",
            ANTHROPIC_MODEL="approved-model-id",
            SAVE_DIALOGS=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "SAVE_DIALOGS=true"):
                nauz_bot.validate_config()


if __name__ == "__main__":
    unittest.main()
