"""Проверки меню плейлистов с настоящими нажатиями клавиш без сети."""

import unittest
from threading import Timer

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from playlist_ui import choose_action, choose_countries


UP, DOWN, ENTER, ESC, BACKSPACE = "\x1b[A", "\x1b[B", "\r", "\x1b", "\x7f"


def press(keys, menu, *args):
    """Запустить меню с изолированным вводом и закрыть канал при зависании."""
    with create_pipe_input() as keyboard:
        keyboard.send_text(keys)
        timeout = Timer(4, keyboard.close)
        timeout.start()
        try:
            with create_app_session(input=keyboard, output=DummyOutput()):
                return menu(*args)
        finally:
            timeout.cancel()


class CountryMenuTests(unittest.TestCase):
    countries = {"Poland": "pl", "Italy": "it", "Albania": "al", "China": "cn"}

    def test_arrow_keys_and_wrapping(self):
        self.assertEqual(press(DOWN * 3 + UP + ENTER, choose_countries, self.countries), ["Italy"])
        self.assertEqual(press(UP + ENTER, choose_countries, self.countries), ["Poland"])

    def test_search_substring_empty_result_and_backspace(self):
        keys = "TaLx" + ENTER + BACKSPACE + ENTER
        self.assertEqual(press(keys, choose_countries, self.countries), ["Italy"])

    def test_filter_changes_keep_selection_and_return_catalog_order(self):
        keys = "pol " + ESC + "ITa " + ESC + "chi" + ENTER
        self.assertEqual(press(keys, choose_countries, self.countries), ["Italy", "Poland"])

    def test_back_restores_selection_and_allows_deselection(self):
        selected = ["Italy", "Poland"]
        self.assertEqual(press(" " + ENTER, choose_countries, self.countries, selected), ["Poland"])
        self.assertEqual(press(DOWN + ENTER, choose_countries, self.countries, ["China"]), ["Italy"])

    def test_scroll_to_last_country(self):
        names = {f"Country {n:02}" for n in range(50)}
        self.assertEqual(press(DOWN * 49 + ENTER, choose_countries, names), ["Country 49"])

    def test_cancel(self):
        for keys in (ESC, "ita\x03"):
            self.assertIsNone(press(keys, choose_countries, self.countries))


class ActionMenuTests(unittest.TestCase):
    def test_defaults_and_actions_for_mixed_selection(self):
        args = (["Italy", "Poland"], {"Poland"}, {"Italy"})
        for moves, expected in [(UP, "new"), ("", "resume"), (DOWN, "update"),
                                (DOWN * 2, "check"), (DOWN * 3, "back")]:
            with self.subTest(expected=expected):
                self.assertEqual(press(moves + ENTER, choose_action, *args), expected)

    def test_new_country_skips_unavailable_actions(self):
        args = (["Italy"], {"Poland"}, set())
        self.assertEqual(press(ENTER, choose_action, *args), "new")
        self.assertEqual(press(DOWN + ENTER, choose_action, *args), "back")
        self.assertIsNone(press("\x03", choose_action, *args))


if __name__ == "__main__":
    unittest.main()
