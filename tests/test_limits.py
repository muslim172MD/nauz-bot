import unittest

import nauz_bot


class InputLimitTests(unittest.TestCase):
    def test_history_size_counts_message_content(self):
        history = [
            {"role": "user", "content": "abc"},
            {"role": "assistant", "content": "de"},
        ]
        self.assertEqual(nauz_bot.history_size_chars(history), 5)

    def test_history_size_handles_missing_content(self):
        self.assertEqual(
            nauz_bot.history_size_chars([{"role": "assistant"}]),
            0,
        )


if __name__ == "__main__":
    unittest.main()
