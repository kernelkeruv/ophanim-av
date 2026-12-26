"""Bounded media inspection shared by the lab and its paired workers.

Uploaded recordings only reach FFmpeg with a restricted set of demuxers.
Optional OphanimAV stages run in a separate process on private derivatives.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from fractions import Fraction
from functools import wraps
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

if __name__ == "__main__":
    # The analysis subprocess runs in isolated mode, outside the source tree.
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "src" if (root / "src").is_dir() else root))

from catalog_schema import AUDIO_EXTENSIONS, IMAGE_EXTENSIONS, VIDEO_EXTENSIONS
from image_fingerprint import HEIF_EXTENSIONS, _phash, _register_heif
from sound_events import FLOOR_DB, LOUD_DB, RISE_DB


INSPECT_SECONDS = 300
STAGE_SECONDS = 900
MAX_EVENTS = 500
MAX_PROXY = 2 * 1024**3
FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts,mpeg,mpegvideo,ogg,mp3,wav,flac,aac,asf,aiff,amr"
INPUT_FLAGS = [
    "-v", "error", "-max_alloc", "134217728", "-protocol_whitelist", "file",
    "-format_whitelist", FORMATS, "-max_streams", "32", "-threads", "2", "-max_pixels", "37748736",
]
STAGE_HELP = {
    "context": "Check that scenedetect and OpenCV are installed and the video is decodable.",
    "objects": "Install ultralytics and av, then set YOLO_MODEL to a trusted local weights file.",
    "speech": "Install faster-whisper and set WHISPER_MODEL to a cached model or a local model directory.",
}


class AnalysisError(ValueError):
    """Only these messages may include details in an API response."""


def _safe(function):
    @wraps(function)
    def call(path, *args, **kwargs):
        try:
            path = Path(path)
            if path.suffix.lower() not in IMAGE_EXTENSIONS | AUDIO_EXTENSIONS | VIDEO_EXTENSIONS:
                raise AnalysisError("Choose a supported image, audio or video file.")
            if not path.is_file() or path.is_symlink():
                raise AnalysisError("The original file is unavailable.")
            return function(path.resolve(), *args, **kwargs)
        except AnalysisError:
            raise
        except subprocess.TimeoutExpired:
            raise AnalysisError("Processing timed out. Try a shorter recording.") from None
        except Exception:
            # Decoder, filesystem and child-process errors may contain private paths.
            raise AnalysisError("Could not read this media. Check the format and try a complete export.") from None
    return call


def _ffmpeg(source, *outputs, timeout=60):
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-filter_threads", "2", *INPUT_FLAGS,
                        "-i", source, *outputs], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=timeout, check=True)
    except FileNotFoundError:
        raise AnalysisError("Install FFmpeg on the processing device.") from None


def _probe(path):
    entries = ("format=duration:format_tags=creation_time,com.apple.quicktime.creationdate:"
               "stream=codec_name,codec_type,width,height,pix_fmt,avg_frame_rate,sample_rate,channels,duration:"
               "stream_disposition=attached_pic:stream_side_data=rotation")
    try:
        data = subprocess.check_output(
            ["ffprobe", *INPUT_FLAGS, "-show_entries", entries, "-of", "json", path],
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    except FileNotFoundError:
        raise AnalysisError("Install FFmpeg with ffprobe on the processing device.") from None
    probe = json.loads(data)
    tracks = {}
    for stream in probe["streams"]:
        if not stream.get("disposition", {}).get("attached_pic"):
            tracks.setdefault(stream["codec_type"], stream)
    video, audio = tracks.get("video"), tracks.get("audio")
    if path.suffix.lower() in AUDIO_EXTENSIONS:
        video = None
        if not audio:
            raise AnalysisError("No audio track found.")
    elif not video:
        raise AnalysisError("No video track found.")
    container = probe.get("format", {})
    duration = float(container.get("duration") or (video or audio).get("duration") or 0)
    if not math.isfinite(duration) or duration < 0:
        raise AnalysisError("Invalid recording duration.")
    return video, audio, duration, container.get("tags", {})


def _capture(metadata, stamp):
    if isinstance(stamp, str) and 10 <= len(stamp) <= 40:
        try:
            parsed = datetime.fromisoformat(stamp[:10].replace(":", "-") + stamp[10:])
            metadata["captured"] = parsed.isoformat(timespec="seconds")
        except ValueError:
            pass


def _photo(path, size):
    if path.suffix.lower() in HEIF_EXTENSIONS:
        try:
            _register_heif()
        except ValueError:
            raise AnalysisError("Install pillow-heif on this device to read HEIC and HEIF photos.") from None
    # Do not let Pillow invoke external helpers for disguised document formats.
    formats = ["JPEG", "PNG", "TIFF", "BMP", "WEBP"]
    if path.suffix.lower() in HEIF_EXTENSIONS:
        formats.append("HEIF")
    with Image.open(path, formats=formats) as image:
        if image.width * image.height > 50_000_000:
            raise AnalysisError("Choose a photo of at most 50 megapixels.")
        exif = image.getexif()
        width, height = image.size
        if exif.get(274) in (5, 6, 7, 8):
            width, height = height, width
        metadata = dict(width=width, height=height, codec=image.format)
        _capture(metadata, exif.get_ifd(34665).get(36867) or exif.get(36867) or exif.get(306))
        image.thumbnail((size, size))
        rgb = ImageOps.exif_transpose(image).convert("RGB")
        rgb.info.clear()
        return rgb, metadata


def _scale(size):
    return (f"scale='min(iw,{size})':'min(ih,{size})':force_original_aspect_ratio=decrease:"
            "force_divisible_by=2,setsar=1")


def _audio_levels(samples, metadata, events):
    if not samples.size:
        raise AnalysisError("Could not decode the audio track.")
    pcm = samples.astype(np.float32) / 32768
    amplitude = np.abs(pcm)
    peak = float(amplitude.max())
    metadata["waveform"] = [round(float(p.max(initial=0)) / (peak or 1), 4)
                            for p in np.array_split(amplitude, 160)]
    metadata["Sample peak"] = f"{20 * math.log10(max(peak, 1e-6)):.1f} dBFS"
    # Use the desktop sound detector's 120 ms windows and rise thresholds.
    levels = []
    last_loud = -2
    for i, offset in enumerate(range(0, len(pcm), 960)):
        db = 10 * math.log10(max(float(np.mean(pcm[offset:offset + 960] ** 2)), 1e-12))
        if db >= LOUD_DB or (db >= FLOOR_DB and i >= 8 and db >= np.median(levels[-42:]) + RISE_DB):
            if i > last_loud + 1:
                events.append(dict(time=round(i * .12, 3), label="Loud sound", detail=f"{db:.1f} dBFS RMS"))
            last_loud = i
        levels.append(db)


def _inspect_av(path, work):
    video, audio, duration, tags = _probe(path)
    metadata = {"codec": (video or audio)["codec_name"].upper()}
    if duration:
        metadata["duration"] = duration
    if not duration or duration > INSPECT_SECONDS:
        metadata["Inspection"] = "First 5 minutes at most"
    _capture(metadata, tags.get("com.apple.quicktime.creationdate") or tags.get("creation_time"))
    events, outputs = [], []
    frames, samples = work / "frames", work / "audio"
    if video:
        width, height = video["width"], video["height"]
        if any(int(s.get("rotation", 0)) % 180 == 90 for s in video.get("side_data_list", [])):
            width, height = height, width
        metadata.update(width=width, height=height)
        rate = video.get("avg_frame_rate")
        if rate and rate != "0/0":
            metadata["Frame rate"] = f"{float(Fraction(rate)):.2f} fps"
        outputs.extend(["-map", "0:V:0", "-t", str(INSPECT_SECONDS), "-frames:v", str(4 * INSPECT_SECONDS),
                        "-vf", "fps=4:start_time=0:eof_action=pass,scale=64:36:flags=fast_bilinear",
                        "-pix_fmt", "gray", "-f", "rawvideo", frames])
    if audio:
        metadata["Audio"] = f"{audio['codec_name'].upper()} · {audio['sample_rate']} Hz · {audio['channels']} ch"
        outputs.extend(["-map", "0:a:0", "-t", str(INSPECT_SECONDS), "-af", "aresample=8000:async=1:first_pts=0",
                        "-ac", "1", "-ar", "8000", "-f", "s16le", samples])
    _ffmpeg(path, *outputs, timeout=120)
    if video:
        pixels = np.fromfile(frames, dtype=np.uint8).reshape(-1, 64 * 36)
        if not pixels.size:
            raise AnalysisError("Could not decode the video track.")
        changes = np.abs(np.diff(pixels.astype(np.int16), axis=0)).mean(axis=1) / 255
        last = -4
        for i, delta in enumerate(changes):
            if delta >= .12 and i - last >= 4:
                events.append(dict(time=(i + 1) / 4, label="Visual change",
                                   detail=f"{delta:.0%} mean pixel difference over 0.25 s"))
                last = i
    if audio:
        _audio_levels(np.fromfile(samples, dtype="<i2"), metadata, events)
    return metadata, events


@_safe
def make_preview(path: Path, destination: Path, *, at: float = 0) -> None:
    """Write a metadata-free JPEG in the correct display orientation."""
    if path == destination.resolve() or path.suffix.lower() in AUDIO_EXTENSIONS:
        raise AnalysisError("Choose a separate preview destination for a photo or video.")
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        output = Path(directory).resolve() / "preview.jpg"
        if path.suffix.lower() in IMAGE_EXTENSIONS:
            photo, _ = _photo(path, 720)
            photo.save(output, quality=86)
        else:
            _ffmpeg(path, "-ss", str(at), "-map", "0:V:0", "-map_metadata", "-1", "-frames:v", "1", "-vf", _scale(720),
                    "-q:v", "3", "-update", "1", output, timeout=25)
        output.replace(destination)


@_safe
def browser_proxy(path: Path, destination: Path) -> None:
    """Create a separate MP4 or MP3 without changing the original."""
    if path == destination.resolve() or path.suffix.lower() in IMAGE_EXTENSIONS:
        raise AnalysisError("Choose a separate playback destination for audio or video.")
    video, audio, duration, _ = _probe(path)
    if duration > 4 * 3600:
        raise AnalysisError("The browser playback limit is four hours. Download the original to play it.")
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        output = Path(directory).resolve() / ("play.mp4" if video else "play.mp3")
        options = ["-map_metadata", "-1", "-map_chapters", "-1", "-fs", str(MAX_PROXY), "-t", "14401"]
        if video:
            options.extend(["-map", "0:V:0", "-movflags", "+faststart"])
            if video["codec_name"] == "h264" and video.get("pix_fmt") == "yuv420p":
                options.extend(["-c:v", "copy"])
            else:
                options.extend(["-vf", _scale(1280), "-c:v", "libx264", "-threads", "2", "-preset", "veryfast",
                                "-crf", "21", "-pix_fmt", "yuv420p", "-fpsmax", "60"])
            if audio:
                options.extend(["-map", "0:a:0", "-ac", "2", "-c:a", "aac", "-b:a", "160k"])
        else:
            options.extend(["-map", "0:a:0", "-ac", "2", "-c:a", "libmp3lame", "-q:a", "3"])
        _ffmpeg(path, *options, output, timeout=600)
        if output.stat().st_size >= MAX_PROXY or _probe(output)[2] > 4 * 3600:
            raise AnalysisError("The playback copy is too large. Download the original to play it.")
        output.replace(destination)


def _stage_input(path, work, stage):
    """Never pass a user-supplied container directly to OpenCV or PyAV."""
    if path.suffix.lower() in IMAGE_EXTENSIONS:
        if stage != "objects":
            raise AnalysisError("Choose object detection for an image.")
        target = work / "photo.png"
        _photo(path, 1600)[0].save(target)
        return target, False
    video, audio, duration, _ = _probe(path)
    if stage == "speech":
        if not audio:
            raise AnalysisError("Speech transcription requires an audio track.")
        target = work / "audio.wav"
        options = ["-map", "0:a:0", "-af", "aresample=16000:async=1:first_pts=0",
                   "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le"]
    else:
        if not video:
            raise AnalysisError("Choose a video for this analysis.")
        target = work / "video.mp4"
        fps = 15 if stage == "context" else 2
        options = ["-map", "0:V:0", "-vf", f"fps={fps}:start_time=0:eof_action=pass," + _scale(640),
                   "-frames:v", str(fps * STAGE_SECONDS), "-pix_fmt", "yuv420p",
                   "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "18"]
    _ffmpeg(path, "-t", str(STAGE_SECONDS), "-fs", str(MAX_PROXY), "-map_metadata", "-1",
            "-map_chapters", "-1", *options, target, timeout=240)
    if target.stat().st_size >= MAX_PROXY:
        raise AnalysisError("This analysis needs a shorter recording.")
    return target, not duration or duration > STAGE_SECONDS


def _detect(path, stage):
    """Called in the isolated subprocess, with network model downloads disabled."""
    import ophanim_av

    events = []
    device = os.environ.get("OPHANIM_LAB_DEVICE", "cpu")
    if stage == "context":
        import cv2
        cv2.setNumThreads(2)
        scenes = ophanim_av.detect_scenes(path, path.parent)
        motion = ophanim_av.compensated_motion(path, path.parent)
        for scene in scenes[1:]:
            events.append(dict(time=scene["start"], label="Scene change", detail="Adaptive scene detector"))
        for item in motion:
            events.append(dict(time=item["start"], label="Motion",
                               detail=f"Camera-compensated motion for {item['end'] - item['start']:.1f} s"))
        metadata = {"Scene changes": len(scenes[1:]), "Motion intervals": len(motion)}
    elif stage == "speech":
        from faster_whisper.utils import download_model
        model = os.environ.get("WHISPER_MODEL", "large-v3")
        if not Path(model).expanduser().is_dir():
            model = download_model(model, local_files_only=True)
        model = Path(model).expanduser().resolve()
        if not all((model / name).is_file() for name in ("model.bin", "tokenizer.json", "config.json")):
            raise AnalysisError(STAGE_HELP[stage])
        segments, info = ophanim_av.transcribe(path, path.parent, str(model), device,
                                              "float16" if device == "cuda" else "int8")
        metadata = {"Speech segments": len(segments), "Language": info.get("language") or "Unknown"}
        for segment in segments:
            events.append(dict(time=segment["start"], label="Speech", detail=segment["text"][:600]))
    elif stage == "objects":
        model, _ = ophanim_av.local_detector(os.environ.get("YOLO_MODEL", "auto"))
        frames, last_seen = 0, {}
        for second, frame in ophanim_av.object_frames(path, 1):
            frames += 1
            result = model.predict(frame, device=device, verbose=False, save=False, conf=.25)[0]
            for *_, score, category in result.boxes.data.tolist():
                name = result.names[int(category)]
                if second - last_seen.get(name, -2) > 1:
                    events.append(dict(time=second, label="Object", detail=f"{name} · {score:.0%} confidence"))
                last_seen[name] = second
        if not frames:
            raise AnalysisError("No decodable frames.")
        metadata = {"Frames checked": frames, "Object classes": len(last_seen)}
    else:
        raise AnalysisError("Unknown analysis stage.")
    return _result(stage, metadata, events)


def _result(stage, metadata, events):
    events.sort(key=lambda event: event["time"])
    if len(events) > MAX_EVENTS:
        metadata[stage.title() + " events"] = f"First {MAX_EVENTS} of {len(events)}"
    return {"metadata": metadata, "events": events[:MAX_EVENTS]}


@_safe
def analyze(path: Path, stage: str = "inspect") -> dict:
    """Return path-free metadata and timed review leads for one stage."""
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory).resolve()
        if stage == "inspect":
            if path.suffix.lower() in IMAGE_EXTENSIONS:
                photo, metadata = _photo(path, 720)
                gray = np.asarray(photo.convert("L"))
                metadata["Mean brightness"] = f"{gray.mean() / 255:.0%}"
                metadata["Preview pHash"] = _phash(gray)
                return _result(stage, metadata, [])
            return _result(stage, *_inspect_av(path, work))
        if stage not in STAGE_HELP:
            raise AnalysisError("Unknown analysis stage.")
        target, limited = _stage_input(path, work, stage)
        env = dict(os.environ, HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
                   TRANSFORMERS_OFFLINE="1", YOLO_OFFLINE="true", YOLO_AUTOINSTALL="false",
                   YOLO_CONFIG_DIR=str(work / "config"))
        child = subprocess.run(
            [sys.executable, "-I", Path(__file__).resolve(), stage, target], cwd=work, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900)
        if child.returncode:
            raise AnalysisError(STAGE_HELP[stage])
        result = json.loads((work / "result.json").read_text(encoding="utf-8"))
        if limited:
            result["metadata"][stage.title() + " coverage"] = "First 15 minutes at most"
        return result


if __name__ == "__main__":
    result = _detect(Path(sys.argv[2]), sys.argv[1])
    Path("result.json").write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
