"""Playback-friendly controls for the local indexer and speaker jobs."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QActionGroup
from PySide6.QtWidgets import QMenu, QMessageBox, QPushButton

import index_control as control

COLOURS = {
    "active": ("#baf3cf", "#0b4929", "#52c890"),
    "manual": ("#ffd2d5", "#741429", "#ef8596"),
    "paused": ("#ffe597", "#533700", "#e8bd4d"),
    "idle": ("#c7e5ff", "#133f62", "#7cb5df"),
}


def resume(parent):
    try:
        control.change("resume")
        return True
    except OSError as error:
        QMessageBox.warning(parent, "Could not resume indexing", str(error))
        return False


def ready(parent):
    if not control.paused():
        return True
    standby = control.player_open() and control.policy().percent == 0
    prompt = "Resume indexing and analysis to start this task?"
    if standby:
        prompt += " This will change the player CPU limit from standby to 25%."
    return (QMessageBox.question(parent, "Indexing paused", prompt, QMessageBox.Yes | QMessageBox.No,
                                 QMessageBox.No) == QMessageBox.Yes and resume(parent))


class IndexPill(QPushButton):
    """One menu for every window, including modal dialogs with ongoing inference."""

    resumed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("indexPill")
        self.setAutoDefault(False)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumWidth(108)
        self.popup = QMenu(self)
        self.setMenu(self.popup)
        self._build_menu()
        self.popup.aboutToShow.connect(self._populate)
        self.previous = None
        self.refresh()
        self.timer = QTimer(self, interval=750)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()

    def refresh(self):
        state, text, count = control.status()
        if self.previous == (state, text, count):
            return
        was_paused = self.previous and self.previous[0] == "paused"
        self.previous = state, text, count
        bg, ink, border = COLOURS[state]
        self.setText(text)
        self.setAccessibleName(f"Indexing controls · {text}")
        self.setProperty("indexState", state)
        self.setStyleSheet(f"""
            QPushButton#indexPill {{
                background: {bg}; color: {ink}; border: 1px solid {border};
                border-radius: 13px; min-height: 24px; padding: 1px 21px 1px 12px; font-weight: 650;
            }}
            QPushButton#indexPill:hover, QPushButton#indexPill:focus {{ border-color: {ink}; }}
            QPushButton#indexPill::menu-indicator {{ subcontrol-position: center right; right: 7px; }}
        """)
        detail = {
            "active": f"{count} task(s) running. The percentage is the CPU limit while the player is open.",
            "manual": "Only tasks you start can run. Scheduled indexing is blocked.",
            "paused": "Indexing and model jobs are paused or finishing a save. Playback remains available.",
            "idle": "Scheduled runs are allowed. Nothing is indexing right now.",
        }[state]
        self.setToolTip(detail + "\nClick for pause, resume and CPU limits.")
        if was_paused and state != "paused":
            self.resumed.emit()

    def _change(self, action, value=None):
        try:
            if action == "resume":
                resume(self)
            else:
                control.change(action, value)
        except OSError as error:
            QMessageBox.warning(self, "Could not change indexing", str(error))
        self.refresh()

    def _build_menu(self):
        m = self.popup
        self.heading = m.addSection("Indexing and analysis")
        self.pause = m.addAction("Pause until resumed", lambda: self._change("pause"))
        self.timed = m.addMenu("Pause for")
        for minutes in (5, 15, 30, 60, 120):
            self.timed.addAction(f"{minutes} minutes",
                                 lambda checked=False, n=minutes: self._change("timeout", n * 60))
        self.resume = m.addAction("Resume now", lambda: self._change("resume"))
        m.addSeparator()
        self.limits = m.addMenu("CPU limit while player is open")
        self.group = QActionGroup(self.limits)
        for value, text in [(0, "Standby · 0%"), (12, "12%"), (25, "25% · default"), (50, "50%")]:
            item = self.limits.addAction(text)
            self.group.addAction(item)
            item.setCheckable(True)
            item.setData(value)
            item.triggered.connect(lambda checked=False, n=value: self._change("limit", n))
        self.manual = m.addAction("Manual indexing only")
        self.manual.setToolTip("Skip scheduled runs. Active tasks continue until you pause them.")
        self.manual.setCheckable(True)
        self.manual.triggered.connect(lambda checked: self._change("manual" if checked else "automatic"))

    def _populate(self):
        current = control.policy()
        count = len(list(control.activities("worker")))
        self.heading.setText(f"Indexing and analysis · {count} task{'s' if count != 1 else ''}")
        self.pause.setEnabled(current.until != -1)
        self.timed.setEnabled(current.percent != 0)
        self.resume.setText("Resume at 25% CPU" if current.percent == 0 else "Resume now")
        self.resume.setEnabled(control.paused())
        for item in self.group.actions():
            item.setChecked(item.data() == current.percent)
        self.manual.setChecked(current.manual)
