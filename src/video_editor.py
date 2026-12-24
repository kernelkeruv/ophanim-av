"""Interactive video transforms and non-destructive MP4 export for both players."""
from dataclasses import replace
from pathlib import Path
import json
import os
import shutil
import tempfile

try:
    from PySide6 import QtCore as C, QtGui as G, QtWidgets as W
    Signal = C.Signal
except ImportError:
    from PyQt6 import QtCore as C, QtGui as G, QtWidgets as W
    Signal = C.pyqtSignal

from video_edits import VideoEdits, clamp, tone_table


def display_frame(frame):
    image = frame.toImage()
    if not image.isNull():
        angle = frame.rotation().value
        if angle:
            image = image.transformed(G.QTransform().rotate(angle))
        if frame.mirrored():
            image = image.mirrored(True, False)
    return image


class VideoCanvas(W.QWidget):
    edited = Signal()
    availabilityChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._image = G.QImage()
        self._rendered = G.QImage()
        self._key = None
        self.edits = VideoEdits()
        self.drag = None
        self.caption = ""
        self.setMinimumSize(240, 150)
        self.setToolTip("Ctrl+scroll up or down to zoom at the pointer. Drag to pan while zoomed.")

    @property
    def image(self):
        return self._image

    @image.setter
    def image(self, image):
        changed = image.isNull() != self._image.isNull()
        self._image = image
        self._key = None
        if image.isNull():
            self._rendered = G.QImage()
        self.update()
        if changed:
            self.availabilityChanged.emit()

    def set_edits(self, edits):
        if self.edits != edits:
            self.edits = edits
            self.setCursor(C.Qt.CursorShape.OpenHandCursor if edits.zoom > 1 else C.Qt.CursorShape.ArrowCursor)
            self.update()
            self.edited.emit()

    def rendered(self):
        image, edits = self._image, self.edits
        if image.isNull():
            return image
        # Zoom and pan change only the paint rectangle, not the frame pixels.
        key = (image.cacheKey(), edits.turns, edits.mirrored, edits.tones)
        if key != self._key:
            if edits.turns:
                image = image.transformed(G.QTransform().rotate(edits.turns * 90))
            if edits.mirrored:
                image = image.mirrored(True, False)
            if edits.tones != (0, 100, 100):
                import numpy as np
                image = image.convertToFormat(G.QImage.Format.Format_RGB888)
                bits = image.constBits()
                if hasattr(bits, "setsize"):
                    bits.setsize(image.sizeInBytes())
                rows = np.frombuffer(bits, dtype=np.uint8).reshape(image.height(), image.bytesPerLine())
                rgb = rows[:, :3*image.width()].reshape(image.height(), image.width(), 3)
                import cv2
                result = cv2.LUT(rgb, np.frombuffer(tone_table(*edits.tones), dtype=np.uint8))
                image = G.QImage(result.data, image.width(), image.height(), result.strides[0],
                                 G.QImage.Format.Format_RGB888).copy()
            self._key, self._rendered = key, image
        return self._rendered

    def _oriented_size(self):
        w, h = self.image.width(), self.image.height()
        return (h, w) if self.edits.turns % 2 else (w, h)

    def _frame_rect(self):
        if self.image.isNull() or not self.width() or not self.height():
            return C.QRectF()
        return C.QRectF(*self.edits.frame_rect(*self._oriented_size(), self.width(), self.height()))

    def image_rect(self):
        """Only the visible picture can receive wheel gestures or hold subtitles."""
        return self._frame_rect().intersected(C.QRectF(self.rect()))

    def export_crop(self):
        if self.edits.zoom <= 1 or self.image.isNull():
            return None
        return self.edits.crop(*self._oriented_size(), (self.width(), self.height()))

    def fill_pane(self):
        if self.image.isNull() or not self.width() or not self.height():
            return
        w, h = self._oriented_size()
        sx, sy = self.width() / w, self.height() / h
        self.drag = None
        self.set_edits(self.edits.viewport(max(sx, sy) / min(sx, sy), .5, .5))

    def paintEvent(self, event):
        painter = G.QPainter(self)
        try:
            self.draw_frame(painter)
        finally:
            painter.end()

    def draw_frame(self, painter):
        painter.fillRect(self.rect(), G.QColor("#090f16"))
        if self.image.isNull():
            return
        painter.setRenderHint(G.QPainter.RenderHint.SmoothPixmapTransform)
        # Qt clips the enlarged picture at the widget edges, including the
        # space above/below or beside the fitted 1x image.
        painter.drawImage(self._frame_rect(), self.rendered())
        if self.caption:
            rect = self.image_rect()
            font = painter.font()
            font.setPixelSize(round(clamp(rect.height() * .043, 15, 54)))
            font.setWeight(G.QFont.Weight.DemiBold)
            painter.setFont(font)
            flags = C.Qt.AlignmentFlag.AlignCenter | C.Qt.TextFlag.TextWordWrap
            area = rect.adjusted(12, 4, -12, -max(10, rect.height() * .04)).toRect()
            box = painter.boundingRect(area, flags, self.caption)
            while box.height() > area.height() * .65 and font.pixelSize() > 11:
                font.setPixelSize(font.pixelSize() - 1)
                painter.setFont(font)
                box = painter.boundingRect(area, flags, self.caption)
            box.moveBottom(area.bottom())
            painter.fillRect(box.adjusted(-7, -4, 7, 4), G.QColor(0, 0, 0, 205))
            painter.setPen(C.Qt.GlobalColor.white)
            painter.drawText(box, flags, self.caption)

    def zoom_by(self, steps, position=None):
        rect, old = self._frame_rect(), self.edits
        if rect.isEmpty() or (position is not None and not rect.contains(position)):
            return
        zoom = clamp(old.zoom * 1.25 ** clamp(steps, -16, 16), 1.0, 8.0)
        if zoom == old.zoom:
            return
        center = C.QRectF(self.rect()).center()
        pointer = position if position is not None else center
        # Keep the same point in the full frame under the cursor, even after
        # an edge was clamped by a pan, rotation or window resize.
        offset = (pointer - center) * (old.zoom / zoom)
        point = pointer - rect.topLeft() - offset
        self.drag = None
        self.set_edits(old.viewport(zoom, point.x() / rect.width(), point.y() / rect.height()))

    def wheelEvent(self, event):
        if event.modifiers() & C.Qt.KeyboardModifier.ControlModifier and not self.image.isNull():
            steps = event.pixelDelta().y()/100 or event.angleDelta().y()/120
            if steps:
                self.zoom_by(steps, event.position())
            event.accept()
            return
        super().wheelEvent(event)

    def mousePressEvent(self, event):
        if self.edits.zoom > 1 and event.button() == C.Qt.MouseButton.LeftButton:
            self.drag = event.position(), self._frame_rect()
            self.setCursor(C.Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.drag and self.edits.zoom > 1:
            start, rect = self.drag
            if not rect.isEmpty():
                point = C.QRectF(self.rect()).center() - rect.topLeft() - (event.position() - start)
                self.set_edits(self.edits.viewport(self.edits.zoom, point.x() / rect.width(), point.y() / rect.height()))
                self.setCursor(C.Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.drag:
            self.drag = None
            self.setCursor(C.Qt.CursorShape.OpenHandCursor if self.edits.zoom > 1 else C.Qt.CursorShape.ArrowCursor)
        super().mouseReleaseEvent(event)


class VideoEditor(C.QObject):
    def __init__(self, window, canvas, video_track=lambda: -1):
        super().__init__(window)
        self.window, self.canvas = window, canvas
        self.video_track = video_track
        self.source = None
        self.version = None
        self.drafts = {}
        self.process = None
        self.dialog = None
        self.sliders = {}
        self.menu = window.menuBar().addMenu("Video edits")
        self.tools = []
        self.operations = {}
        for label, callback in (
            ("Rotate 90° counterclockwise (CCW)", lambda: self.change(self.canvas.edits.rotate(-1))),
            ("Rotate 90° clockwise (CW)", lambda: self.change(self.canvas.edits.rotate(1))),
            ("Rotate 180°", lambda: self.change(self.canvas.edits.rotate(2))),
            ("Flip horizontally", lambda: self.change(self.canvas.edits.flip())),
            ("Flip vertically", lambda: self.change(self.canvas.edits.flip(vertical=True))),
            ("", None),
            ("Zoom in", lambda: canvas.zoom_by(1)), ("Zoom out", lambda: canvas.zoom_by(-1)),
            ("Fill playback pane", canvas.fill_pane),
            ("Fit entire frame", lambda: self.change(self.canvas.edits.viewport(1, 0.5, 0.5))),
            ("Brightness, contrast and gamma…", self.adjust),
        ):
            if callback:
                action = self.menu.addAction(label)
                action.triggered.connect(callback)
                self.tools.append(action)
                self.operations[label] = callback
            else:
                self.menu.addSeparator()
        self.reset_action = self.menu.addAction("Reset all edits")
        self.reset_action.triggered.connect(lambda: self.change(VideoEdits()))
        self.menu.addSeparator()
        self.save_action = self.menu.addAction("Save edited copy…")
        self.save_action.setShortcut(G.QKeySequence("Ctrl+Shift+S"))
        self.save_action.triggered.connect(self.choose_export)
        self.cancel_action = self.menu.addAction("Cancel export")
        self.cancel_action.triggered.connect(self.cancel)
        canvas.availabilityChanged.connect(self.update_actions)
        canvas.edited.connect(self.update_actions)
        self.update_actions()

    def set_source(self, path):
        if self.source and self.version:
            if self.canvas.edits != VideoEdits():
                self.drafts[self.source] = self.version, self.canvas.edits
            else:
                self.drafts.pop(self.source, None)
        self.source = Path(path) if path else None
        try:
            self.version = self.stamp(self.source) if self.source else None
        except OSError:
            self.version = None
        self.canvas.drag = None
        self.canvas.image = G.QImage()
        self.canvas.caption = ""
        version, edits = self.drafts.get(self.source, (None, VideoEdits()))
        self.change(edits if self.version and self.version == version else VideoEdits())
        self.update_actions()

    def has_edits(self, path):
        if path == self.source:
            return self.canvas.edits != VideoEdits()
        if path in self.drafts:
            try:
                return self.stamp(path) == self.drafts[path][0]
            except OSError:
                pass
        return False

    def change(self, edits):
        self.canvas.set_edits(edits)

    def update_actions(self):
        active = self.source is not None and not self.canvas.image.isNull()
        for action in self.tools:
            action.setEnabled(active)
        if self.dialog:
            self.dialog.setEnabled(active)
        dirty = active and self.canvas.edits != VideoEdits()
        self.reset_action.setEnabled(dirty)
        self.save_action.setEnabled(dirty and self.process is None)
        self.cancel_action.setEnabled(self.process is not None)
        for key, (slider, value) in self.sliders.items():
            amount = getattr(self.canvas.edits, key)
            with C.QSignalBlocker(slider):
                slider.setValue(amount)
            value.setText(f"{amount:+d}%" if key == "brightness" else f"{amount/100:.2f}×")

    def adjust(self):
        if self.dialog is None:
            self.dialog = W.QDialog(self.window)
            self.dialog.setWindowTitle("Video adjustments")
            layout = W.QGridLayout(self.dialog)
            for i, (name, lo, hi) in enumerate((("brightness", -100, 100), ("contrast", 0, 300), ("gamma", 10, 400))):
                slider = W.QSlider(C.Qt.Orientation.Horizontal)
                slider.setRange(lo, hi)
                slider.setMinimumWidth(200)
                slider.setAccessibleName(name.capitalize())
                label = W.QLabel()
                self.sliders[name] = slider, label
                layout.addWidget(W.QLabel(name.capitalize()), i, 0)
                layout.addWidget(slider, i, 1)
                layout.addWidget(label, i, 2)
                slider.valueChanged.connect(lambda v, key=name: self.change(replace(self.canvas.edits, **{key:v})))
            reset = W.QPushButton("Reset adjustments")
            reset.clicked.connect(lambda: self.change(replace(self.canvas.edits, brightness=0, contrast=100, gamma=100)))
            close = W.QPushButton("Close")
            close.clicked.connect(self.dialog.close)
            layout.addWidget(reset, 3, 1)
            layout.addWidget(close, 3, 2)
        self.update_actions()
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def choose_export(self):
        if not self.source:
            return
        directory = self.source.parent / "Ophanim edits"
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
        except OSError:
            directory = Path.home()
        filename, _ = W.QFileDialog.getSaveFileName(self.window, "Save edited video copy", str(
            directory / (self.source.stem + "-edited.mp4")), "MP4 video (*.mp4)",
            options=W.QFileDialog.Option.DontConfirmOverwrite)
        if not filename:
            return
        try:
            self.start_export(Path(filename))
        except (OSError, ValueError) as error:
            W.QMessageBox.warning(self.window, "Could not save edited video", str(error))

    def start_export(self, destination):
        if self.process is not None or self.source is None or self.canvas.edits == VideoEdits():
            raise ValueError("Open and edit a video before saving a copy.")
        source, edits = self.source, self.canvas.edits
        destination = Path(destination).absolute()
        if not destination.suffix:
            destination = destination.with_suffix(".mp4")
        if os.path.lexists(destination):
            raise FileExistsError(f"Choose a new filename. This path already exists:\n{destination}")
        if destination.suffix.lower() != ".mp4":
            raise ValueError("Choose an MP4 filename for the edited copy.")
        program = shutil.which("ffmpeg")
        probe = shutil.which("ffprobe")
        if not program or not probe:
            raise ValueError("FFmpeg and ffprobe are required to export edited video.")
        self.source_stamp = self.stamp(source)
        if self.source_stamp != self.version:
            raise ValueError("The source changed after it was opened. Reopen it before exporting.")
        handle, temp = tempfile.mkstemp(prefix=".ophanim-edit-", suffix=".mp4", dir=destination.parent)
        os.close(handle)
        self.temporary, self.destination, self.export_source = Path(temp), destination, source
        self.cancelled, self.errors = False, b""
        self.probing, self.probe_data = True, bytearray()
        self.encoder, self.export_edits = program, edits
        self.export_crop = self.canvas.export_crop()
        self.export_track = self.video_track()
        proc = self.process = C.QProcess(self)
        proc.readyReadStandardError.connect(self.read_error)
        proc.readyReadStandardOutput.connect(self.progress)
        proc.finished.connect(self.finished)
        proc.errorOccurred.connect(self.process_error)
        self.update_actions()
        self.message(f"Saving {destination.name}…")
        proc.start(probe, ["-v", "error", "-protocol_whitelist", "file", "-show_entries",
                           "stream=index,codec_type,codec_name:stream_disposition=default,attached_pic",
                           "-of", "json", str(source)])

    @staticmethod
    def stamp(path):
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns

    def read_error(self):
        self.errors = (self.errors + bytes(self.process.readAllStandardError()))[-4096:]

    def progress(self):
        if not self.process:
            return
        data = bytes(self.process.readAllStandardOutput())
        if self.probing:
            self.probe_data.extend(data)
            return
        for line in data.splitlines():
            if line.startswith(b"out_time="):
                stamp = line[9:].decode("ascii", "replace").split(".")[0]
                self.message(f"Saving {self.destination.name} · {stamp} encoded")

    def process_error(self, error):
        if error == C.QProcess.ProcessError.FailedToStart:
            self.complete("Could not start " + ("ffprobe." if self.probing else "FFmpeg."))

    def finished(self, code, status):
        if self.process is None:
            return
        self.read_error()
        if self.cancelled:
            result = "Video export cancelled."
        elif code or status != C.QProcess.ExitStatus.NormalExit:
            result = "Video export failed. " + self.errors.decode("utf-8", "replace").strip()[-600:]
        elif self.probing:
            self.progress()
            try:
                streams = json.loads(self.probe_data)["streams"]
                args = self.export_edits.export_args(self.export_source, self.temporary, streams, self.export_track,
                                                     crop=self.export_crop)
            except (KeyError, ValueError) as error:
                self.complete(f"Could not read the source streams. {error}")
                return
            self.probing, self.errors = False, b""
            self.process.start(self.encoder, args)
            return
        else:
            try:
                if self.stamp(self.export_source) != self.source_stamp:
                    raise ValueError("The source changed during export.")
                # QFile::rename refuses a pre-existing target, including one created during encoding.
                temporary = C.QFile(str(self.temporary))
                if not temporary.rename(str(self.destination)):
                    raise OSError(temporary.errorString())
                result = f"Saved edited video to {self.destination}"
            except (OSError, ValueError) as error:
                result = f"Could not publish edited video. {error}"
        self.complete(result)

    def complete(self, result):
        try:
            self.temporary.unlink(missing_ok=True)
        except OSError as error:
            result += f" · Temporary file {self.temporary}: {error}"
        self.process.deleteLater()
        self.process = None
        self.update_actions()
        self.message(result)

    def message(self, text):
        self.window.statusBar().showMessage(text)

    def cancel(self):
        if self.process:
            self.cancelled = True
            self.process.kill()

    def shutdown(self):
        proc = self.process
        if proc:
            self.cancel()
            proc.waitForFinished(5000)
