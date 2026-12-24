"""Editable Qt video output for the review library's existing transport controls."""
import vlc
from PySide6.QtCore import QUrl
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink

from video_editor import display_frame


class ReviewVideo:
    def __init__(self, canvas, parent, captions):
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

    def frame(self, frame):
        if frame.isValid() and not self.media.source().isEmpty():
            # The playback clock can be several frames ahead of the image on screen.
            start = frame.startTime()
            self.frame_us = start if start >= 0 else max(0, self.media.position()) * 1000
            self.canvas.image = display_frame(frame)

    def open(self, path):
        self.media.setSource(QUrl.fromLocalFile(str(path)))

    def update_caption(self, position):
        text = self.captions.at(position)
        if self.captions.current == "embedded" and self.captions.button.isChecked():
            text = self.sink.subtitleText()
        if self.canvas.caption != text:
            self.canvas.caption = text
            self.canvas.update()

    def detach(self):
        self.media.stop()
        self.media.setSource(QUrl())
        self.frame_us = None
        self.canvas.caption = ""

    def play(self):
        self.media.play()

    def pause(self):
        self.media.pause()

    def stop(self):
        self.media.stop()

    def set_time(self, ms):
        self.media.setPosition(ms)

    def get_time(self):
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
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            return vlc.State.Ended
        if self.media.isPlaying():
            return vlc.State.Playing
        if self.media.playbackState() == QMediaPlayer.PlaybackState.PausedState:
            return vlc.State.Paused
        if status == QMediaPlayer.MediaStatus.LoadingMedia:
            return vlc.State.Opening
        return vlc.State.Stopped
