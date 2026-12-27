"""Send an explicit selection to the owner's paired lab, through the device helper."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QProcess, Qt
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QLabel,
                               QListWidget, QPushButton, QVBoxLayout)


def device_command():
    folder = Path(__file__).resolve().parent
    script = (folder.parent if folder.name == "src" else folder) / "lab" / "device.py"
    if script.is_file() and not getattr(sys, "frozen", False):
        return [sys.executable, str(script)]
    executable = shutil.which("ophanim-device")
    return [executable] if executable else []


class LabUpload(QDialog):
    def __init__(self, parent, paths):
        super().__init__(parent)
        self.paths = paths
        self.command = device_command()
        self.uploaded = 0
        self.origin = None
        self.stopping = False
        self.setWindowTitle("Upload selection to lab")
        self.resize(610, 380)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        self.destination = QLabel("Paired lab")
        self.destination.setTextFormat(Qt.PlainText)
        self.destination.setWordWrap(True)
        self.destination.setObjectName("paneTitle")
        layout.addWidget(self.destination)
        self.cases = QComboBox()
        self.cases.setPlaceholderText("Select a destination case…")
        self.cases.setEnabled(False)
        layout.addWidget(self.cases)
        layout.addWidget(QLabel(f"Original files to upload ({len(paths):,})"))
        self.files = QListWidget()
        self.files.setSelectionMode(QAbstractItemView.NoSelection)
        self.files.setTextElideMode(Qt.ElideNone)
        self.files.addItems([str(p) for p in paths])
        layout.addWidget(self.files)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        buttons.addStretch()
        self.cancel = QPushButton("Cancel")
        self.cancel.clicked.connect(self.reject)
        self.upload = QPushButton("Upload originals")
        self.upload.setEnabled(False)
        self.upload.clicked.connect(self._send)
        self.cases.currentIndexChanged.connect(lambda index: self.upload.setEnabled(index >= 0))
        for button in (self.cancel, self.upload):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        layout.addLayout(buttons)

        self.process = QProcess(self)
        self.process.finished.connect(self._finished)
        self.process.errorOccurred.connect(self._failed)
        config = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "ophanim-av" / "lab-device.json"
        if not self.command:
            self._stop("Install the OphanimAV device companion or run the player from source.")
        elif not config.is_file():
            self._pairing_help()
        else:
            self.status.setText("Checking available cases…")
            self._start(["cases", "--json"])

    def _pairing_help(self):
        args = [*self.command, "pair", "--url", "LAB_URL"]
        command = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
        self._stop("In the lab, choose Sources & devices → Pair device. Replace LAB_URL with your "
                   "lab's HTTPS address in this terminal command. Enter the token at the prompt.\n" + command)

    def _start(self, args):
        self.process.start(self.command[0], self.command[1:] + args)

    def _stop(self, text):
        self.status.setText(text)
        self.cancel.setText("Close")
        self.upload.hide()

    def _failed(self, error):
        if error == QProcess.FailedToStart:
            self._stop("Could not start the device companion. Check the installation.")

    def _finished(self, code, status):
        if self.stopping:
            return
        output = bytes(self.process.readAllStandardOutput())
        errors = bytes(self.process.readAllStandardError())
        if code or status != QProcess.NormalExit:
            if b"HTTP 401" in errors or b"pair command" in errors:
                self._pairing_help()
            elif b"paired lab changed" in errors:
                self._stop("The paired lab changed. Reopen this dialog to check the destination.")
            elif self.origin:
                self._stop(f"Upload stopped after {self.uploaded:,} of {len(self.paths):,} files. "
                           "Check the case, connection and original file. The maximum file size is 2 GiB.")
            else:
                self._stop("Could not load cases. Check your connection and the paired lab.")
            return
        if not self.origin:
            try:
                data = json.loads(output)
                self.origin = data["url"]
                self.destination.setText(f"Upload to {self.origin}")
                for row in data["cases"]:
                    title = " · ".join(filter(None, [row["title"], row["reference"], row["id"][:8]]))
                    self.cases.addItem(title, row["id"])
            except (ValueError, KeyError, TypeError):
                self._stop("Could not read the case list. Check your lab and device versions.")
                return
            self.cases.setCurrentIndex(-1)
            if not self.cases.count():
                self._stop("Create a case in the lab first, then reopen this dialog.")
                return
            self.cases.setEnabled(True)
            self.status.setText("The lab will store these originals, including embedded metadata, "
                                "and inspect them automatically. Local review notes stay here.")
            return
        row = self.files.item(self.uploaded)
        state = "Already in case" if output.startswith(b"Already in case") else "Uploaded"
        row.setText(f"{state} · {row.text()}")
        self.uploaded += 1
        if self.uploaded == len(self.paths):
            self._stop("All selected files are in the case.")
        else:
            self._send()

    def _send(self):
        self.cases.setEnabled(False)
        self.upload.hide()
        self.cancel.setText("Stop")
        self.files.scrollToItem(self.files.item(self.uploaded))
        self.status.setText(f"Sending {self.uploaded + 1:,} of {len(self.paths):,}. "
                            "Stopping leaves completed uploads in the case.")
        self._start(["upload", "--case", self.cases.currentData(), "--expect-url", self.origin,
                     "--", str(self.paths[self.uploaded])])

    def shutdown(self):
        self.stopping = True
        if self.process.state() != QProcess.NotRunning:
            self.process.kill()
            self.process.waitForFinished(2000)

    def done(self, code):
        self.shutdown()
        super().done(code)


def upload_selection(parent, records):
    paths = [Path(row.path).absolute() for row in records]
    if paths:
        dialog = LabUpload(parent, paths)
        try:
            dialog.exec()
        finally:
            dialog.shutdown()
            dialog.deleteLater()
