"""Appearance preferences for the review player, independent of media and catalog."""
from functools import lru_cache
from string import Template

from PySide6.QtGui import QActionGroup, QColor, QIcon, QPalette, QPixmap
from PySide6.QtWidgets import QApplication, QColorDialog

PRESETS = {"dark": "#85d7de", "light": "#126792", "red": "#ff5e6b", "blue": "#549dff"}
CUSTOM = {"custom-dark": "Custom dark", "custom-light": "Custom light"}
DEFAULT_COLOUR = "#ab82ff"


def _mix(base, tint, amount):
    a, b = QColor(base).getRgb(), QColor(tint).getRgb()
    return QColor(*(round(x + (y - x) * amount) for x, y in zip(a[:3], b[:3]))).name()


def luminance(colour):
    def linear(x):
        return x / 12.92 if x <= .04045 else ((x + .055) / 1.055) ** 2.4
    r, g, b, _ = QColor(colour).getRgbF()
    return .2126 * linear(r) + .7152 * linear(g) + .0722 * linear(b)


def contrast(a, b):
    lo, hi = sorted((luminance(a), luminance(b)))
    return (hi + .05) / (lo + .05)


@lru_cache(maxsize=2048)
def _voice_colour(number, base, alternate, text):
    # Start with sky, blue, indigo and turquoise, then spread beyond the blues.
    # Stable palette slots preserve a voice's colour when its number changes.
    hues = (196, 213, 235, 171, 33, 326, 143, 272, 6, 52, 295, 90)
    cycle, slot = divmod(number - 1, len(hues))
    hue = (hues[slot] + cycle * 137.508) % 360
    saturation = (.86, .81, .65, .72, .68)[(slot + cycle) % 5]
    lightness = (.76, .67, .56, .63)[(slot + cycle) % 4]
    if luminance(base) > .5:
        lightness = 1 - lightness
    swatch = QColor.fromHslF(hue / 360, saturation, lightness).name()
    for step in range(41):
        colour = _mix(swatch, text, step / 40)
        if min(contrast(colour, base), contrast(colour, alternate)) >= 4.5:
            return colour
    return text


def voice_colour(number, theme):
    if not number:
        return theme["muted"]
    return _voice_colour(number, theme["base"], theme["alternate"], theme["text"])


def theme_colours(key, custom=DEFAULT_COLOUR):
    """Keep the requested accent intact on buttons, adjusting its text and link variants."""
    if key in CUSTOM and isinstance(custom, str) and QColor.isValidColorName(custom):
        accent = QColor(custom).name()
    else:
        accent = PRESETS.get(key, PRESETS["dark"])
    light = key in ("light", "custom-light")
    intensity = .5 if key in ("dark", "light") else 1

    def tint(dark, pale, amount):
        return _mix(pale if light else dark, accent, amount * intensity * (.52 if light else 1))

    colours = {
        "accent": accent,
        "on_accent": max(("#000000", "#ffffff"), key=lambda c: contrast(accent, c)),
        "window": tint("#0b0e14", "#e6eaf0", .055),
        "panel": tint("#151a22", "#f6f8fb", .085),
        "base": tint("#0d1219", "#ffffff", .04),
        "alternate": tint("#151b23", "#f1f4f8", .065),
        "header": tint("#19232d", "#e8edf3", .12),
        "button": tint("#222c37", "#e9eef4", .14),
        "hover": tint("#2c3745", "#d9e2ed", .22),
        "line": tint("#3a4856", "#a9b6c5", .19),
        "border": tint("#506071", "#8896a6", .22),
        "text": "#152333" if light else "#f0f5fa",
        "muted": "#415064" if light else "#bbc9d7",
        "disabled": "#5b6878" if light else "#94a5b7",
        "warning": "#805000" if light else "#ffd05a",
        "success": "#10633d" if light else "#82e4bf",
    }
    # A black or white custom accent still needs visible links on its matching base.
    for step in range(21):
        link = _mix(accent, colours["text"], step / 20)
        if min(contrast(link, colours[bg]) for bg in ("base", "panel", "header")) >= 4.5:
            break
    colours["link"] = link
    colours["selection"] = _mix(colours["base"], link, .30)
    return colours


def _swatch(colour):
    pixmap = QPixmap(16, 16)
    pixmap.fill(QColor(colour))
    return QIcon(pixmap)


class ThemeMenu:
    def __init__(self, window, settings, changed):
        self.window, self.settings, self.changed = window, settings, changed
        self.menu = window.menuBar().addMenu("&Theme")
        self.group = QActionGroup(self.menu)
        self.actions = {}
        for key in (*PRESETS, *CUSTOM):
            if key == "custom-dark":
                self.menu.addSeparator()
            action = self.menu.addAction(CUSTOM.get(key, key.title()))
            action.setCheckable(True)
            action.setData(key)
            self.group.addAction(action)
            self.actions[key] = action
        self.group.triggered.connect(lambda action: self.select(action.data()))
        self.choose = self.menu.addAction("Choose custom colour…")
        self.choose.triggered.connect(self._choose_colour)
        colour = settings.value("appearance/colour", DEFAULT_COLOUR, type=str)
        self.custom = QColor(colour).name() if QColor.isValidColorName(colour) else DEFAULT_COLOUR
        key = settings.value("appearance/theme", "dark", type=str)
        self.select(key if key in self.actions else "dark", save=False)

    def _choose_colour(self):
        picked = QColorDialog.getColor(QColor(self.custom), self.window, "Choose a custom theme colour",
                                       QColorDialog.DontUseNativeDialog)
        if picked.isValid():
            self.custom = picked.name()
            self.select("custom-light" if self.key in ("light", "custom-light") else "custom-dark")

    def select(self, key, *, save=True):
        self.key = key
        self.actions[key].setChecked(True)
        for name, action in self.actions.items():
            action.setIcon(_swatch(PRESETS.get(name, self.custom)))
            action.setText(CUSTOM.get(name, name.title()) + ("  ✓" if name == key else ""))
        self.choose.setText(f"Choose custom colour…  {self.custom.upper()}")
        colours = theme_colours(key, self.custom)
        palette = QPalette()
        for role, name in (
            (QPalette.Window, "panel"), (QPalette.WindowText, "text"), (QPalette.Base, "base"),
            (QPalette.AlternateBase, "alternate"), (QPalette.Text, "text"), (QPalette.Button, "button"),
            (QPalette.ButtonText, "text"), (QPalette.Highlight, "selection"), (QPalette.HighlightedText, "text"),
            (QPalette.PlaceholderText, "muted"), (QPalette.Link, "link"), (QPalette.Mid, "line"),
            (QPalette.ToolTipBase, "panel"), (QPalette.ToolTipText, "text"),
        ):
            palette.setColor(role, QColor(colours[name]))
        QApplication.setPalette(palette)
        self.window.setStyleSheet(STYLE.substitute(colours))
        self.changed(colours)
        if save:
            self.settings.setValue("appearance/theme", key)
            self.settings.setValue("appearance/colour", self.custom)
            self.settings.sync()


STYLE = Template("""
    QMainWindow, QMenuBar, QStatusBar, QSplitter::handle { background: $window; color: $text; }
    QDialog, QMenu, QToolTip { background: $panel; color: $text; }
    QMenuBar::item:selected, QMenu::item:selected { background: $selection; color: $text; }
    QMenu::separator { background: $line; height: 1px; margin: 4px; }
    QLabel, QCheckBox, QRadioButton, QGroupBox { color: $text; }
    QMenu::item:disabled, QCheckBox:disabled, QLabel:disabled { color: $disabled; }
    QWidget#libraryPane, QWidget#playerPane {
        background: $panel; border: 1px solid $line; border-radius: 10px;
    }
    QLabel#dropHint { border: 1px dashed $border; border-radius: 5px; color: $muted; padding: 5px; }
    QLabel#dropHint[hover="true"] { background: $selection; border-color: $link; }
    QLabel#paneTitle { font-size: 20px; font-weight: 650; color: $text; }
    QLabel#summary, QLabel#stageCaption { color: $muted; }
    QLabel#accentTitle, QLabel#speakerTitle { color: $link; font-weight: 600; }
    QLabel#speakerTitle { font-size: 17px; }
    QLabel#bookmarkStamp, QLabel[warning="true"] { color: $warning; font-weight: 600; }
    QWidget#stageIdle, QStackedWidget#stage { background: $base; border-radius: 7px; }
    QTableView, QListView, QTreeView, QTextEdit, QPlainTextEdit, QComboBox QAbstractItemView {
        background: $base; alternate-background-color: $alternate; color: $text;
        border: 1px solid $line; border-radius: 4px;
        selection-background-color: $selection; selection-color: $text;
    }
    QHeaderView::section, QTableCornerButton::section {
        background: $header; color: $text; border: none; border-bottom: 1px solid $line; padding: 5px;
    }
    QLineEdit, QComboBox, QAbstractSpinBox {
        color: $text; background: $base; border: 1px solid $border;
        border-radius: 5px; padding: 4px; selection-background-color: $selection; selection-color: $text;
    }
    QComboBox QLineEdit, QAbstractSpinBox QLineEdit { border: none; padding: 0; }
    QLineEdit#librarySearch { padding: 7px; }
    QPushButton, QToolButton { background: $button; color: $text; border: 1px solid $border;
        border-radius: 5px; padding: 5px 10px; }
    QPushButton:hover, QToolButton:hover { background: $hover; }
    QPushButton:pressed, QToolButton:pressed { background: $selection; }
    QPushButton#captions:checked, QPushButton#playSelected:enabled {
        background: $accent; color: $on_accent; border-color: $link; font-weight: 650;
    }
    QToolButton#captionChoice { padding: 5px 16px 5px 8px; }
    QToolButton#frameBookmark { background: #332c1b; color: #ffd05a;
        border: 1px solid #826733; border-radius: 5px; padding: 5px 20px 5px 9px; }
    QToolButton#frameBookmark:hover { background: #493a1d; }
    QPushButton#retryTranscript:enabled { background: #20633c; border-color: #409761; color: white; }
    QPushButton#retryTranscript:hover:enabled { background: #287649; }
    QPushButton:disabled, QToolButton:disabled, QToolButton#frameBookmark:disabled {
        background: $header; color: $disabled; border-color: $line;
    }
    QPushButton:focus, QLineEdit:focus, QComboBox:focus, QAbstractSpinBox:focus, QTableView:focus {
        border: 1px solid $link;
    }
    QTabWidget::pane { border: 1px solid $line; background: $panel; }
    QTabBar::tab { padding: 6px 12px; color: $muted; background: $header; }
    QTabBar::tab:selected { color: $text; border-bottom: 2px solid $link; background: $selection; }
    QSlider::groove:horizontal { height: 4px; background: $line; border-radius: 2px; }
    QSlider::sub-page:horizontal { background: $link; }
    QSlider::handle:horizontal { width: 12px; margin: -4px 0; border-radius: 6px; background: $link; }
    QCheckBox { spacing: 5px; }
    QCheckBox::indicator:unchecked { background: $base; border: 1px solid $border; border-radius: 2px; }
    QCheckBox::indicator:unchecked:hover { border-color: $link; }
    QScrollBar:vertical { background: $base; width: 12px; }
    QScrollBar:horizontal { background: $base; height: 12px; }
    QScrollBar::handle { background: $border; border-radius: 4px; margin: 2px; }
    QScrollBar::handle:vertical { min-height: 24px; }
    QScrollBar::handle:horizontal { min-width: 24px; }
    QScrollBar::handle:hover { background: $link; }
    QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
    QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
""")
