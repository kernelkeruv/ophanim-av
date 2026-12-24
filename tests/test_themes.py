"""Exercise real Qt theme actions with temporary preferences and no user library."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QColorDialog, QMainWindow

from review_theme import CUSTOM, DEFAULT_COLOUR, PRESETS, ThemeMenu, contrast, theme_colours


class ThemeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(QApplication.setPalette, self.app.palette())
        self.filename = str(Path(tmp.name) / "preferences.ini")
        self.updates = []

    def menu(self):
        window = QMainWindow()
        self.addCleanup(window.close)
        return ThemeMenu(window, QSettings(self.filename, QSettings.IniFormat), self.updates.append)

    def test_presets_update_styles_and_restore(self):
        menu = self.menu()
        self.assertEqual(menu.key, "dark")
        styles = set()
        for key, colour in PRESETS.items():
            menu.actions[key].trigger()
            self.assertEqual(menu.group.checkedAction().data(), key)
            self.assertEqual(self.updates[-1]["accent"], colour)
            styles.add(menu.window.styleSheet())
            self.assertEqual(self.menu().key, key)
        self.assertEqual(len(styles), len(PRESETS))

    def test_picker_preserves_light_or_dark_and_cancel_keeps_last_choice(self):
        menu = self.menu()
        menu.actions["light"].trigger()
        with patch.object(QColorDialog, "getColor", return_value=QColor("#cd5060")):
            menu.choose.trigger()
        self.assertEqual(menu.key, "custom-light")
        menu.actions["custom-dark"].trigger()
        before = len(self.updates)
        with patch.object(QColorDialog, "getColor", return_value=QColor()):
            menu.choose.trigger()
        self.assertEqual(len(self.updates), before)
        restored = self.menu()
        self.assertEqual((restored.key, restored.custom), ("custom-dark", "#cd5060"))
        restored.actions["red"].trigger()
        restored.actions["custom-light"].trigger()
        self.assertEqual(self.updates[-1]["accent"], "#cd5060")

    def test_custom_colours_have_readable_text_and_links(self):
        for key in (*PRESETS, *CUSTOM):
            for accent in ("#ffffff", "#000000", "#777777", "#ffff00", "#00ff00", "#0000ff", "#ff0000"):
                with self.subTest(key=key, accent=accent):
                    colours = theme_colours(key, accent)
                    if key in CUSTOM:
                        self.assertEqual(colours["accent"], accent)
                    for fg, bg in (("on_accent", "accent"), ("text", "selection"), ("text", "button"),
                                   ("muted", "base"), ("warning", "base"), ("success", "base"),
                                   ("link", "panel"), ("link", "header"), ("link", "base")):
                        self.assertGreaterEqual(contrast(colours[fg], colours[bg]), 4.5, (fg, bg))

    def test_invalid_preference_falls_back_to_defaults(self):
        settings = QSettings(self.filename, QSettings.IniFormat)
        settings.setValue("appearance/theme", "missing")
        settings.setValue("appearance/colour", "invalid colour")
        settings.sync()
        menu = self.menu()
        self.assertEqual((menu.key, menu.custom), ("dark", DEFAULT_COLOUR))
