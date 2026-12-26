"""Shared local inspection actions for the two Ophanim review players."""

import argparse
from pathlib import Path
import subprocess
import sys

from catalog_schema import IMAGE_EXTENSIONS
from image_fingerprint import HEIF_EXTENSIONS

PHOTO_FILTER = " ".join("*" + ext for ext in sorted(IMAGE_EXTENSIONS | {".gif"}))
INSPECTIONS = {
    "media": ("Media metadata", "Media files (*)"),
    "image": ("Image fingerprint", f"Images ({PHOTO_FILTER});;All files (*)"),
    "profile": ("Apple profile or MDM record", "Apple records (*.plist *.mobileconfig *.mobileprovision *.provisionprofile *.p7m *.p7s *.json);;All files (*)"),
}


def image_command(path):
    # Fedora provides contrib for system Python. The HEIF decoder is installed
    # in the application's own environment.
    python = sys.executable if Path(path).suffix.lower() in HEIF_EXTENSIONS else "/usr/bin/python3"
    return [python, "-I", str(Path(__file__).with_name("image_fingerprint.py")), "--", str(path)]


def add_inspection_arguments(parser):
    group = parser.add_mutually_exclusive_group()
    for kind, (title, _) in INSPECTIONS.items():
        group.add_argument(f"--inspect-{kind}", type=Path, metavar="FILE", help=f"Inspect {title} and exit")


def run_requested_inspection(args):
    for kind in INSPECTIONS:
        path = getattr(args, f"inspect_{kind}")
        if path is None:
            continue
        try:
            if kind == "image":
                return subprocess.run(image_command(path)).returncode
            if kind == "media":
                from apple_media_review import inspect_media
                print(inspect_media(path))
            else:
                from apple_profile_review import inspect_apple_profile
                print(inspect_apple_profile(path))
            return 0
        except (OSError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    return None


def show_inspection(window, kind, path, heading=""):
    from video_editor import C, W
    QProcess = C.QProcess
    QDialog, QDialogButtonBox = W.QDialog, W.QDialogButtonBox
    QPlainTextEdit, QVBoxLayout = W.QPlainTextEdit, W.QVBoxLayout
    title = INSPECTIONS[kind][0] if not heading else "File details"
    path = str(path)
    dialog = QDialog(window)
    dialog.setWindowTitle(f"{title} · {Path(path).name}")
    dialog.resize(720, 490)
    layout = QVBoxLayout(dialog)
    report = QPlainTextEdit(dialog)
    report.setReadOnly(True)
    prefix = heading + "\n\n" if heading else ""
    report.setPlainText(prefix + "Reading local file…")
    layout.addWidget(report)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    process = QProcess(dialog)

    def finished(code, exit_status):
        ok = code == 0 and exit_status == QProcess.ExitStatus.NormalExit
        data = process.readAllStandardOutput() if ok else process.readAllStandardError()
        report.setPlainText(prefix + (bytes(data).decode("utf-8", "replace").strip() or "Inspection failed."))

    process.finished.connect(finished)
    process.errorOccurred.connect(lambda error: report.setPlainText(prefix + process.errorString()))
    if kind == "image":
        program, *arguments = image_command(path)
        process.start(program, arguments)
    else:
        process.start(sys.executable, [str(Path(__file__).resolve()), f"--inspect-{kind}", path])
    try:
        dialog.exec()
    finally:
        if process.state() != QProcess.ProcessState.NotRunning:
            process.kill()
            process.waitForFinished(2000)
        dialog.deleteLater()



def add_inspection_menu(window):
    from video_editor import W

    def choose(kind):
        title, file_filter = INSPECTIONS[kind]
        path, _ = W.QFileDialog.getOpenFileName(window, title, "", file_filter)
        if path:
            show_inspection(window, kind, path)

    menu = window.menuBar().addMenu("Inspect")
    for kind, (title, _) in INSPECTIONS.items():
        menu.addAction(title + "…").triggered.connect(lambda checked=False, k=kind: choose(k))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_inspection_arguments(parser)
    result = run_requested_inspection(parser.parse_args())
    if result is None:
        parser.error("Select a file to inspect.")
    sys.exit(result)
