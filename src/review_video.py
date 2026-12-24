"""Editable Qt video output for the review library's existing transport controls."""
from bisect import bisect_left, bisect_right
from collections import deque

import vlc
from PySide6.QtCore import QObject, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QImage, QTransform
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink

from video_editor import display_frame


class FrameWindow(QThread):
    """Read a short window of presentation times without decoding or indexing a whole file."""
    def __init__(self, parent, video, centre, *, decode=False):
        super().__init__(parent)
        self.path = video.source().toLocalFile()
        self.track = max(0, video.activeVideoTrack())
        self.centre = centre
        self.decode = decode
        self.image = None
        self.times = []
        self.error = ""

    def run(self):
        try:
            import av

            with av.open(self.path) as container:
                video = container.streams.video[self.track]
                unit = video.time_base * 1_000_000
                origin = container.start_time or 0
                if self.decode:
                    self._decode_frame(container, video, origin, unit)
                    return
                start = max(self.centre - 1_500_000, 0)
                if start:
                    container.seek(int((start + origin) / unit), stream=video, backward=True)
                # Presentation order can differ from decode order. Stop only once
                # the decoder timestamp has passed the requested neighbourhood.
                limit = self.centre + 1_500_000
                times = set()
                for packet in container.demux(video):
                    if self.isInterruptionRequested():
                        return
                    pts = packet.pts if packet.pts is not None else packet.dts
                    if pts is None or not packet.size:
                        continue
                    stamp = round(pts * unit) - origin
                    if stamp >= 0:
                        times.add(stamp)
                    if stamp > limit and packet.dts is not None and packet.dts * unit - origin > limit:
                        # Discard future reference frames whose intervening frames
                        # may still be waiting in the packet stream.
                        boundary = min(t for t in times if t > limit)
                        times = {t for t in times if t <= boundary}
                        break
                self.times = sorted(times)
                if not self.times:
                    self.error = "No video frame timestamps available."
        except (OSError, IndexError, ValueError, TypeError, ImportError, RuntimeError) as exc:
            self.error = f"Could not read frame timestamps · {exc}"

    def _decode_frame(self, container, video, origin, unit):
        """Retrieve a frame when Qt cannot seek to it, including frames past a short container duration."""
        container.seek(max(0, round((self.centre + origin) / unit)), stream=video, backward=True)
        for frame in container.decode(video):
            if self.isInterruptionRequested():
                return
            if frame.pts is None:
                continue
            stamp = round(frame.pts * unit) - origin
            if stamp > self.centre + 1:
                break
            if abs(stamp - self.centre) <= 1:
                rgb = frame.reformat(format="rgb24")
                self.image = QImage(rgb.planes[0], rgb.width, rgb.height, rgb.planes[0].line_size,
                                    QImage.Format_RGB888).copy()
                return
        self.error = "The requested frame could not be decoded."


def adjacent_frame(times, anchor, direction):
    """Find the adjacent presentation timestamp, allowing 1 µs of Qt/PyAV rounding."""
    if not times or anchor < times[0] - 1 or anchor > times[-1] + 1:
        return None
    if direction > 0:
        index = bisect_right(times, anchor + 1)
    else:
        index = bisect_left(times, anchor - 1) - 1
    return times[index] if 0 <= index < len(times) else None


class ReviewVideo(QObject):
    stepped = Signal()
    step_error = Signal(str)

    def __init__(self, canvas, parent, captions):
        super().__init__(parent)
        self.reader = self.step_target = None
        self.frame_times = []
        self.pending = deque()
        self.workers = set()
        self.fallback = QTimer(self, singleShot=True, interval=450)
        self.fallback.timeout.connect(self._verify_step)
        self.angle, self.mirrored = 0, False
        self.canvas = canvas
        self.media = QMediaPlayer(parent)
        self.audio = QAudioOutput(parent)
        self.sink = QVideoSink(parent)
        self.captions = captions
        self.frame_us = None
        self.media.setAudioOutput(self.audio)
        self.media.setVideoSink(self.sink)
        self.sink.videoFrameChanged.connect(self.frame)
        self.media.positionChanged.connect(self.update_caption)
        self.sink.subtitleTextChanged.connect(lambda _: self.update_caption(self.media.position()))

    def _cancel_steps(self):
        self.fallback.stop()
        self.pending.clear()
        self.step_target = None
        if self.reader:
            self.reader.requestInterruption()
            self.reader = None

    def step(self, direction, seconds):
        if not self.media.isSeekable():
            self.step_error.emit("This video is not ready for seeking.")
            return
        if seconds:
            target = self.get_time() + direction * seconds * 1000
            self._cancel_steps()
            if self.media.playbackState() == QMediaPlayer.StoppedState:
                self.media.pause()
            self.media.setPosition(max(0, min(target, self.media.duration() - 1)))
            self.stepped.emit()
            return
        if self.step_target is None:
            self.step_target = self.frame_us if self.frame_us is not None else self.media.position() * 1000
        self.fallback.stop()
        if self.reader and self.reader.decode:
            self.reader.requestInterruption()
            self.reader = None
        self.media.pause()
        self.pending.append(direction)
        self._advance()

    def _advance(self, lookup_centre=None):
        if self.reader:
            return
        while self.pending:
            direction = self.pending[0]
            target = adjacent_frame(self.frame_times, self.step_target, direction)
            if target is None:
                if lookup_centre == self.step_target:
                    # No adjacent frame even after a fresh lookup at this point.
                    self.pending.popleft()
                    continue
                self._start_reader()
                return
            self.pending.popleft()
            self.step_target = target
        # Qt can display the preceding frame at the exact timestamp boundary.
        position = self.step_target // 1000 + 1 if self.step_target else 0
        self.media.setPosition(min(position, max(0, self.media.duration() - 1)))
        self.update_caption(self.get_time())
        self.fallback.start()
        self.stepped.emit()

    def _verify_step(self):
        if (self.step_target is not None and self.reader is None and
                (self.frame_us is None or abs(self.frame_us - self.step_target) > 1)):
            self._start_reader(decode=True)

    def _start_reader(self, *, decode=False):
        self.reader = FrameWindow(self, self.media, self.step_target, decode=decode)
        self.workers.add(self.reader)
        self.reader.finished.connect(self._window_ready)
        self.reader.start()

    def _window_ready(self):
        reader = self.sender()
        self.workers.discard(reader)
        reader.deleteLater()
        if reader is not self.reader:
            return
        self.reader = None
        if reader.error:
            self._cancel_steps()
            self.step_error.emit(reader.error)
            return
        if reader.decode:
            image = reader.image
            if self.angle:
                image = image.transformed(QTransform().rotate(self.angle))
            if self.mirrored:
                image = image.mirrored(True, False)
            self.frame_us = reader.centre
            self.canvas.image = image
            self.update_caption(self.get_time())
            return
        self.frame_times = reader.times
        self._advance(reader.centre)

    def shutdown(self):
        self.detach()
        for worker in self.workers:
            worker.requestInterruption()
            worker.wait()

    def frame(self, frame):
        if frame.isValid() and not self.media.source().isEmpty():
            # The playback clock can be several frames ahead of the image on screen.
            start = frame.startTime()
            if self.step_target is not None:
                if abs(start - self.step_target) > 1:
                    return
                self.fallback.stop()
            self.angle, self.mirrored = frame.rotation().value, frame.mirrored()
            self.frame_us = start if start >= 0 else max(0, self.media.position()) * 1000
            self.canvas.image = display_frame(frame)

    def open(self, path):
        self.media.setSource(QUrl.fromLocalFile(str(path)))

    def update_caption(self, position):
        if self.step_target is not None:
            position = round(self.step_target / 1000)
        text = self.captions.at(position)
        if self.captions.current == "embedded" and self.captions.button.isChecked():
            text = self.sink.subtitleText()
        if self.canvas.caption != text:
            self.canvas.caption = text
            self.canvas.update()

    def detach(self):
        self._cancel_steps()
        self.media.stop()
        self.frame_times = []
        self.media.setSource(QUrl())
        self.frame_us = None
        self.canvas.caption = ""

    def play(self):
        self._cancel_steps()
        self.media.play()

    def pause(self):
        self.media.pause()

    def stop(self):
        self._cancel_steps()
        self.media.stop()

    def set_time(self, ms):
        self._cancel_steps()
        self.media.setPosition(ms)

    def get_time(self):
        if self.step_target is not None and not self.pending:
            return round(self.step_target / 1000)
        return self.media.position()

    def get_length(self):
        return self.media.duration()

    def is_playing(self):
        return self.media.isPlaying()

    def set_rate(self, rate):
        self.media.setPlaybackRate(rate)

    def get_state(self):
        status = self.media.mediaStatus()
        if status == QMediaPlayer.MediaStatus.InvalidMedia:
            return vlc.State.Error
        if self.step_target is not None:
            return vlc.State.Paused
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            return vlc.State.Ended
        if self.media.isPlaying():
            return vlc.State.Playing
        if self.media.playbackState() == QMediaPlayer.PlaybackState.PausedState:
            return vlc.State.Paused
        if status == QMediaPlayer.MediaStatus.LoadingMedia:
            return vlc.State.Opening
        return vlc.State.Stopped
