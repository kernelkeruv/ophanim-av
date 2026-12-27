"""Language selection and speech sampling for the local review player."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from PySide6.QtCore import QLocale, QProcess, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from review_index import IndexPill
from speech_languages import TRANSLATION_CODES, WHISPER_CODES, mt_code, mt_ready


def index_command():
    """Use the installed launcher or the adjacent indexer when running from source."""
    launcher = shutil.which("ophanim-index") or str(Path.home() / ".local/bin/ophanim-index")
    if Path(launcher).is_file() or getattr(sys, "frozen", False):
        return [launcher]
    return [sys.executable, str(Path(__file__).resolve().with_name("ophanim_av.py"))]


def language_name(code):
    special = {"auto": "Auto-detect", "mixed": "Mixed languages", "jw": "Javanese", "tl": "Tagalog",
               "nn": "Norwegian Nynorsk", "no": "Norwegian", "ns": "Northern Sotho", "yue": "Cantonese",
               "ilo": "Ilocano", "ceb": "Cebuano", "ast": "Asturian", "haw": "Hawaiian"}
    if code in special:
        return special[code]
    value = QLocale.codeToLanguage(code or "")
    if value == QLocale.AnyLanguage or value == QLocale.C:
        return (code or "Original").upper()
    return QLocale.languageToString(value)


def populate(box, codes):
    common = ("en", "de", "fr", "es")
    for code in (*common, *sorted(set(codes) - set(common), key=language_name)):
        box.addItem(f"{language_name(code)}  ({code})", code)


class LanguageOptions(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        form = QFormLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        self.source = QComboBox()
        self.source.addItem("Auto-detect with Whisper", "auto")
        self.source.addItem("Mixed languages · detect per window", "mixed")
        populate(self.source, WHISPER_CODES)
        self.target = QComboBox()
        self.target.addItem("Original language only", "")
        populate(self.target, TRANSLATION_CODES)
        form.addRow("Spoken language", self.source)
        form.addRow("Also translate to", self.target)

    def validate(self, spoken, reuse):
        target = self.target.currentData()
        if not target:
            return "Choose a translation language." if reuse else ""
        if mt_code(spoken) == target:
            return "Choose a different translation language or select Original language only."
        if spoken == "mixed" and (reuse or target != "en"):
            return "For mixed speech, transcribe with Whisper and choose English or original subtitles."
        if reuse and not spoken:
            return "Select the language of the saved transcript."
        if target != "en" or reuse:
            if not mt_ready():
                return "Local text translation is unavailable. Run speech_languages.py --install-translation."
            if spoken and mt_code(spoken) not in TRANSLATION_CODES:
                return "This source requires a new Whisper transcription for an English translation."
        return ""

    def arguments(self):
        args = ["--language", self.source.currentData()]
        if self.target.currentData():
            args.extend(["--subtitle-language", self.target.currentData()])
        return args


class LanguageDialog(QDialog):
    """Detect speech in an isolated process. A manual choice always stays selected."""
    def __init__(self, parent, path, derived, *, existing=False, saved=None):
        super().__init__(parent)
        self.setWindowTitle("Transcribe and translate")
        self.setMinimumWidth(520)
        self.resize(565, 330)
        self.detected = None
        self.saved = saved
        self.existing = existing
        layout = QVBoxLayout(self)
        layout.setSpacing(11)
        layout.addWidget(IndexPill(self))
        title = QLabel()
        title.setTextFormat(Qt.PlainText)
        title.setWordWrap(True)
        title.setText(path.name)
        layout.addWidget(title)
        self.result = QLabel("Whisper is checking speech samples locally…")
        self.result.setObjectName("accentTitle")
        self.result.setWordWrap(True)
        layout.addWidget(self.result)
        self.suggestion = QPushButton()
        self.suggestion.setAutoDefault(False)
        self.suggestion.hide()
        self.suggestion.clicked.connect(self._use_detected)
        layout.addWidget(self.suggestion, 0, Qt.AlignLeft)
        self.checking = True
        self.skip = QPushButton("Skip sample check")
        self.skip.setAutoDefault(False)
        self.skip.clicked.connect(self._skip)
        layout.addWidget(self.skip, 0, Qt.AlignLeft)
        self.options = LanguageOptions(self)
        layout.addWidget(self.options)
        self.reuse = QCheckBox("Translate the saved transcript only · keep its wording and timing")
        self.reuse.setVisible(existing)
        layout.addWidget(self.reuse)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        layout.addStretch()
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.submit = self.buttons.button(QDialogButtonBox.Ok)
        self.submit.setMinimumWidth(200)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.options.source.currentIndexChanged.connect(self._update)
        self.options.target.currentIndexChanged.connect(self._update)
        self.reuse.toggled.connect(self._update)
        self.job = QProcess(self)
        self.job.finished.connect(self._detected)
        self.job.errorOccurred.connect(self._failed)
        program, *prefix = index_command()
        self.job.start(program, [*prefix, "--file", str(path), "--derived", str(derived), "--detect-language"])
        self._update()

    def _failed(self, *_):
        self.result.setText("Could not sample this file. Choose a language or use Auto-detect when transcribing.")
        self._finish_check()

    def _skip(self):
        self.job.kill()
        self.job.waitForFinished(2000)
        self.result.setText("Sample check skipped. Auto-detect is still available.")
        self._finish_check()

    def _finish_check(self):
        self.checking = False
        self.skip.hide()
        self._update()

    def _detected(self, exit_code, *_):
        if exit_code:
            self._failed()
            return
        try:
            samples = json.loads(bytes(self.job.readAllStandardOutput()).splitlines()[-1])
            if not samples:
                self.result.setText("No clear speech in the samples. You can still select the language manually.")
                return
            best = samples[0]
            self.detected = best["code"]
            guesses = [f"{language_name(g['code'])} ({g['score']:.1%})" for g in samples]
            result = "Whisper suggests " + "  ·  ".join(guesses)
            if best["score"] < 0.7:
                result += ". Low confidence. Please check the language."
            elif len(samples) > 1:
                result += ". If speakers change languages, try Mixed languages."
            self.result.setText(result)
            self.suggestion.setText(f"Use {language_name(self.detected)}")
        except (ValueError, KeyError, IndexError, TypeError):
            self._failed()
        finally:
            self._finish_check()

    def _use_detected(self):
        self.options.source.setCurrentIndex(self.options.source.findData(self.detected))

    def _update(self):
        source = self.options.source.currentData()
        target = self.options.target.currentData()
        reuse = self.reuse.isChecked()
        spoken = self.saved if reuse and source == "auto" else None if source == "auto" else source
        self.suggestion.setVisible(bool(self.detected and self.detected != source and not reuse))
        error = self.options.validate(spoken, reuse)
        self.submit.setEnabled(not error and (reuse or not self.checking))
        self.submit.setText("Translate saved text" if reuse else "Transcribe && translate" if target else "Transcribe")
        info = []
        if reuse:
            if spoken:
                info.append(f"Translate saved {language_name(spoken)} text locally.")
        else:
            if self.detected and source not in ("auto", "mixed", self.detected):
                info.append(f"Your selection of {language_name(source)} overrides the sample estimate.")
            if source == "auto":
                info.append("Auto-detect checks the recording again when you start.")
            if self.existing:
                info.append("A new transcript replaces the displayed version. The previous one is kept in history.")
        if target:
            info.append("A separate timed subtitle track will appear under CC.")
        self.hint.setText(error or " ".join(info) or "Whisper will create timed subtitles locally.")
        self.hint.setProperty("warning", bool(error))
        self.hint.style().unpolish(self.hint)
        self.hint.style().polish(self.hint)

    def arguments(self):
        args = self.options.arguments()
        if self.reuse.isChecked():
            args.append("--translate-existing")
        elif self.existing:
            args.append("--retry-transcript")
        return args

    def done(self, result):
        if self.job.state() != QProcess.NotRunning:
            self.job.kill()
            self.job.waitForFinished(2000)
        super().done(result)
