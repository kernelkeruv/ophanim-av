#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import tempfile
import traceback
from pathlib import Path
from typing import Any, Iterable

from catalog_prune import reconcile
from index_control import start_worker, worker_threads
from catalog_schema import IMAGE_EXTENSIONS, LIBRARY_EXTENSIONS, MEDIA_EXTENSIONS, VIDEO_EXTENSIONS, init_db, init_review
from speech_languages import (MODES, TRANSLATION_CODES, cue_digest, detect_languages,
                              language_metadata, mt_code, translate_segments, translation_model)




def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def elapsed_seconds(start: float) -> float:
    return round(max(0.0, time.perf_counter() - start), 3)


def json_dump(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def run(cmd: list[str], *, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess[str]:
    logging.debug("RUN %s", " ".join(cmd))
    return subprocess.run(
        cmd,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        check=check,
    )


def sha256_file(path: Path, chunk_size: int = 8 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def ffprobe(path: Path) -> dict[str, Any]:
    result = run([
        "ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)
    ], capture=True)
    return json.loads(result.stdout)


def duration_from_probe(probe: dict[str, Any]) -> float:
    with contextlib.suppress(Exception):
        return float(probe.get("format", {}).get("duration", 0.0))
    for stream in probe.get("streams", []):
        with contextlib.suppress(Exception):
            return float(stream.get("duration", 0.0))
    return 0.0


def video_stream(probe: dict[str, Any]) -> dict[str, Any] | None:
    return next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), None)


def fps_from_probe(probe: dict[str, Any]) -> float:
    stream = video_stream(probe)
    if not stream:
        return 0.0
    rate = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "0/1"
    try:
        numerator, denominator = rate.split("/", 1)
        return float(numerator) / max(float(denominator), 1.0)
    except Exception:
        return 0.0


def upsert_media(
    conn: sqlite3.Connection,
    source: Path,
    digest: str,
    probe: dict[str, Any],
    work_dir: Path,
    *,
    commit: bool = True,
) -> int:
    stat = source.stat()
    media_type = "video" if video_stream(probe) else "audio"
    conn.execute(
        """
        INSERT INTO media(source_path, sha256, size_bytes, mtime_ns, duration, media_type, work_dir, status, indexed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'processing', ?)
        ON CONFLICT(source_path) DO UPDATE SET
            sha256=excluded.sha256,
            size_bytes=excluded.size_bytes,
            mtime_ns=excluded.mtime_ns,
            duration=excluded.duration,
            media_type=excluded.media_type,
            work_dir=excluded.work_dir,
            status='processing',
            error=NULL,
            indexed_at=excluded.indexed_at
        """,
        (
            str(source), digest, stat.st_size, stat.st_mtime_ns, duration_from_probe(probe),
            media_type, str(work_dir), now_iso(),
        ),
    )
    media_id = int(conn.execute("SELECT id FROM media WHERE source_path = ?", (str(source),)).fetchone()[0])
    conn.execute("DELETE FROM transcript_words WHERE media_id = ?", (media_id,))
    conn.execute("DELETE FROM transcript WHERE media_id = ?", (media_id,))
    conn.execute("DELETE FROM events WHERE media_id = ?", (media_id,))
    if commit:
        conn.commit()
    return media_id


def extract_audio(source: Path, wav_path: Path) -> None:
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_path),
    ])


def timestamp_srt(seconds: float) -> str:
    milliseconds = max(0, int(round(seconds * 1000)))
    hours, milliseconds = divmod(milliseconds, 3_600_000)
    minutes, milliseconds = divmod(milliseconds, 60_000)
    secs, milliseconds = divmod(milliseconds, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{milliseconds:03}"


def timestamp_vtt(seconds: float) -> str:
    return timestamp_srt(seconds).replace(",", ".")


def write_subtitles(work_dir: Path, segments: list[dict[str, Any]], stem="transcript") -> None:
    srt_lines: list[str] = []
    vtt_lines: list[str] = ["WEBVTT", ""]
    txt_lines: list[str] = []
    for index, segment in enumerate(segments, start=1):
        text = segment["text"].strip()
        srt_lines.extend([
            str(index),
            f"{timestamp_srt(segment['start'])} --> {timestamp_srt(segment['end'])}",
            text,
            "",
        ])
        vtt_lines.extend([
            f"{timestamp_vtt(segment['start'])} --> {timestamp_vtt(segment['end'])}",
            text,
            "",
        ])
        txt_lines.append(f"[{timestamp_vtt(segment['start'])}] {text}")
    (work_dir / f"{stem}.srt").write_text("\n".join(srt_lines), encoding="utf-8")
    (work_dir / f"{stem}.vtt").write_text("\n".join(vtt_lines), encoding="utf-8")
    (work_dir / f"{stem}.txt").write_text("\n".join(txt_lines) + "\n", encoding="utf-8")
    json_dump(work_dir / f"{stem}.json", segments)


def _wav_metrics(wav_path: Path) -> tuple[float, float]:
    """Return duration seconds and RMS dBFS for a PCM WAV file."""
    import math
    import wave
    import numpy as np

    with wave.open(str(wav_path), "rb") as handle:
        frames = handle.getnframes()
        rate = max(1, handle.getframerate())
        width = handle.getsampwidth()
        raw = handle.readframes(frames)
    duration = frames / rate
    if not raw or width != 2:
        return duration, -120.0
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    if samples.size == 0:
        return duration, -120.0
    rms = float(np.sqrt(np.mean(np.square(samples), dtype=np.float64)))
    if rms <= 0.0:
        return duration, -120.0
    return duration, 20.0 * math.log10(rms / 32768.0)


def _release_cuda() -> None:
    import gc
    gc.collect()
    with contextlib.suppress(Exception):
        import torch
        torch.cuda.empty_cache()
        torch.cuda.ipc_collect()


def transcribe(
    wav_path: Path,
    work_dir: Path,
    model_name: str,
    device: str,
    compute_type: str,
    *,
    language=None,
    task="transcribe",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from faster_whisper import WhisperModel

    duration, rms_dbfs = _wav_metrics(wav_path)
    requested = (language or os.environ.get("WHISPER_LANGUAGE") or "auto").strip().lower()
    if requested not in MODES:
        raise ValueError(f"Unsupported Whisper language {requested!r}")
    mixed = requested == "mixed"
    language = None if requested in ("auto", "mixed") else requested
    metadata_name = "transcription-metadata.json" if task == "transcribe" else "translation.en.meta.json"

    if duration < 0.50:
        logging.info(
            "Skipping Whisper for %.3f-second audio; below useful transcription threshold",
            duration,
        )
        segments: list[dict[str, Any]] = []
        metadata = {
            "language": language,
            "language_probability": None,
            "duration": duration,
            "duration_after_vad": 0.0,
            "model": model_name,
            "device": device,
            "compute_type": compute_type,
            "rms_dbfs": rms_dbfs,
            "skipped_short_audio": True,
        }
        json_dump(work_dir / metadata_name, metadata)
        return segments, metadata

    logging.info(
        "Loading Whisper model %s on %s with %s; audio RMS %.1f dBFS",
        model_name,
        device,
        compute_type,
        rms_dbfs,
    )
    model = None
    try:
        model = WhisperModel(
            model_name,
            device=device,
            compute_type=compute_type,
            cpu_threads=worker_threads(),
            num_workers=1,
        )
        if (mixed or language not in (None, "en") or task == "translate") and not model.model.is_multilingual:
            raise ValueError("A multilingual Whisper model is required for this language.")

        def materialize(vad_filter: bool):
            segment_iter, info = model.transcribe(
                str(wav_path),
                language=language,
                task=task,
                multilingual=mixed,
                language_detection_segments=3,
                language_detection_threshold=0.85,
                beam_size=5,
                best_of=5,
                vad_filter=vad_filter,
                word_timestamps=task == "transcribe",
                condition_on_previous_text=not mixed,
            )
            output: list[dict[str, Any]] = []
            for segment in segment_iter:
                words = []
                for word in segment.words or []:
                    words.append({
                        "start": word.start,
                        "end": word.end,
                        "word": word.word,
                        "probability": word.probability,
                    })
                output.append({
                    "start": float(segment.start),
                    "end": float(segment.end),
                    "text": segment.text.strip(),
                    "avg_logprob": getattr(segment, "avg_logprob", None),
                    "no_speech_prob": getattr(segment, "no_speech_prob", None),
                    "words": words,
                })
            return output, info

        segments, info = materialize(True)
        used_vad = True
        if not segments and duration >= 3.0 and rms_dbfs > -52.0:
            logging.warning(
                "VAD removed all %.1f seconds despite RMS %.1f dBFS; retrying without VAD",
                duration,
                rms_dbfs,
            )
            segments, info = materialize(False)
            used_vad = False

        metadata = {
            "requested_language": requested,
            "task": task,
            "language": info.language,
            "language_probability": info.language_probability if language is None else None,
            "duration": info.duration,
            "duration_after_vad": getattr(info, "duration_after_vad", None),
            "model": model_name,
            "device": device,
            "compute_type": compute_type,
            "rms_dbfs": rms_dbfs,
            "vad_filter": used_vad,
        }
        json_dump(work_dir / metadata_name, metadata)
        return segments, metadata
    finally:
        if model is not None:
            with contextlib.suppress(Exception):
                model.model.unload_model()
        model = None
        if device == "cuda":
            _release_cuda()


def apply_sentiment(segments: list[dict[str, Any]], device: str) -> None:
    """Run low-priority text classification on CPU to preserve GPU VRAM."""
    from transformers import pipeline

    classifier = pipeline(
        "text-classification",
        model="cardiffnlp/twitter-roberta-base-sentiment-latest",
        device=-1,
        truncation=True,
    )
    texts = [segment["text"][:500] or " " for segment in segments]
    try:
        for start in range(0, len(texts), 8):
            batch = classifier(texts[start:start + 8])
            for offset, result in enumerate(batch):
                segments[start + offset]["sentiment_label"] = str(result["label"]).lower()
                segments[start + offset]["sentiment_score"] = float(result["score"])
    finally:
        classifier = None
        _release_cuda()


def diarize(wav_path: Path, work_dir: Path, token: str, device: str) -> list[dict[str, Any]]:
    os.environ.setdefault("PYANNOTE_METRICS_ENABLED", "0")
    import torch
    from pyannote.audio import Pipeline

    pipeline = Pipeline.from_pretrained("pyannote/speaker-diarization-community-1", token=token)
    if device == "cuda":
        pipeline.to(torch.device("cuda"))
    output = pipeline(str(wav_path))
    annotation = getattr(output, "exclusive_speaker_diarization", None) or output.speaker_diarization
    turns: list[dict[str, Any]] = []
    for turn, _, speaker in annotation.itertracks(yield_label=True):
        turns.append({"start": float(turn.start), "end": float(turn.end), "speaker": str(speaker)})
    json_dump(work_dir / "diarization.json", turns)
    del pipeline
    with contextlib.suppress(Exception):
        torch.cuda.empty_cache()
    return turns


def assign_speakers(segments: list[dict[str, Any]], turns: list[dict[str, Any]]) -> None:
    for segment in segments:
        best_speaker = None
        best_overlap = 0.0
        for turn in turns:
            overlap = max(0.0, min(segment["end"], turn["end"]) - max(segment["start"], turn["start"]))
            if overlap > best_overlap:
                best_overlap = overlap
                best_speaker = turn["speaker"]
        segment["speaker"] = best_speaker


def detect_scenes(source: Path, work_dir: Path) -> list[dict[str, Any]]:
    from scenedetect import AdaptiveDetector, SceneManager, open_video

    video = open_video(str(source))
    manager = SceneManager()
    manager.add_detector(AdaptiveDetector(adaptive_threshold=3.0, min_scene_len=15))
    manager.detect_scenes(video=video, show_progress=False)
    scenes = [
        {"start": start.seconds, "end": end.seconds, "label": "scene"}
        for start, end in manager.get_scene_list(start_in_scene=True)
    ]
    json_dump(work_dir / "scenes.json", scenes)
    return scenes


def compensated_motion(source: Path, work_dir: Path, sample_seconds: float = 0.5) -> list[dict[str, Any]]:
    import cv2
    import numpy as np

    capture = cv2.VideoCapture(str(source))
    fps = capture.get(cv2.CAP_PROP_FPS) or 30.0
    stride = max(1, int(round(fps * sample_seconds)))
    orb = cv2.ORB_create(nfeatures=700)
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
    previous = None
    index = 0
    samples: list[dict[str, Any]] = []
    active_start: float | None = None
    active_peak = 0.0
    intervals: list[dict[str, Any]] = []

    while True:
        ok, frame = capture.read()
        if not ok:
            break
        if index % stride != 0:
            index += 1
            continue
        timestamp = index / fps
        height, width = frame.shape[:2]
        scale = min(1.0, 640.0 / max(width, 1))
        if scale < 1.0:
            frame = cv2.resize(frame, (int(width * scale), int(height * scale)))
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (5, 5), 0)
        score = 0.0
        if previous is not None:
            kp1, desc1 = orb.detectAndCompute(previous, None)
            kp2, desc2 = orb.detectAndCompute(gray, None)
            aligned = gray
            if desc1 is not None and desc2 is not None and len(kp1) >= 8 and len(kp2) >= 8:
                matches = sorted(matcher.match(desc1, desc2), key=lambda match: match.distance)[:120]
                if len(matches) >= 8:
                    src = np.float32([kp2[m.trainIdx].pt for m in matches]).reshape(-1, 1, 2)
                    dst = np.float32([kp1[m.queryIdx].pt for m in matches]).reshape(-1, 1, 2)
                    matrix, _ = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC)
                    if matrix is not None:
                        aligned = cv2.warpAffine(gray, matrix, (previous.shape[1], previous.shape[0]))
            diff = cv2.absdiff(previous, aligned)
            _, mask = cv2.threshold(diff, 28, 255, cv2.THRESH_BINARY)
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
            score = float(cv2.countNonZero(mask)) / float(mask.size)
        samples.append({"time": timestamp, "score": score})
        active = score >= 0.025
        if active and active_start is None:
            active_start = timestamp
            active_peak = score
        elif active:
            active_peak = max(active_peak, score)
        elif active_start is not None:
            intervals.append({
                "start": active_start,
                "end": timestamp + sample_seconds,
                "label": "compensated-motion",
                "confidence": min(1.0, active_peak / 0.15),
            })
            active_start = None
            active_peak = 0.0
        previous = gray
        index += 1

    if active_start is not None:
        intervals.append({
            "start": active_start,
            "end": index / fps,
            "label": "compensated-motion",
            "confidence": min(1.0, active_peak / 0.15),
        })
    capture.release()
    json_dump(work_dir / "motion-samples.json", samples)
    json_dump(work_dir / "motion-intervals.json", intervals)
    return intervals


def detect_objects(
    source: Path,
    work_dir: Path,
    model_name: str,
    device: str,
    fps: float,
    stride: int,
) -> list[dict[str, Any]]:
    """Track objects and create a review proxy with synchronized boxes and motion state."""
    import cv2
    from ultralytics import YOLO
    from yolo_auto import resolve

    force_cpu = model_name.startswith("cpu::")
    if force_cpu:
        model_name = model_name[5:]
    yolo_runtime = resolve(model_name, force_device="cpu" if force_cpu else None)
    selected = yolo_runtime["selected"]
    model_name = selected["model_path"]
    yolo_device = selected["device"]
    logging.info("YOLO runtime: model=%s device=%s policy=%s latency=%s ms", selected["model"], yolo_device, yolo_runtime["policy"], selected.get("latency_ms_640"))
    json_dump(work_dir / "yolo-runtime.json", yolo_runtime)

    model = YOLO(model_name)
    stride = max(1, stride)
    source_fps = max(float(fps), 1.0)
    output_fps = max(1.0, source_fps / stride)

    motion_samples_path = work_dir / "motion-samples.json"
    try:
        motion_samples = json.loads(motion_samples_path.read_text(encoding="utf-8"))
    except Exception:
        motion_samples = []
    motion_index = 0

    results = model.track(
        source=str(source),
        stream=True,
        persist=True,
        tracker="botsort.yaml",
        device=yolo_device,
        vid_stride=stride,
        imgsz=int(os.environ.get("YOLO_IMGSZ", "640")),
        quantize=(16 if yolo_device not in {"cpu", "mps"} and os.environ.get("YOLO_FP16", "1") == "1" else None),
        channels_last=(yolo_device not in {"cpu", "mps"} and os.environ.get("YOLO_CHANNELS_LAST", "1") == "1"),
        batch=1,
        conf=0.25,
        iou=0.5,
        verbose=False,
        save=False,
    )

    detections_path = work_dir / "objects.jsonl"
    detections_path.unlink(missing_ok=True)
    silent_preview = work_dir / "annotated-preview.silent.mp4"
    final_preview = work_dir / "annotated-preview.mp4"
    silent_preview.unlink(missing_ok=True)
    final_preview.unlink(missing_ok=True)

    writer = None
    events: list[dict[str, Any]] = []
    last_seen: dict[tuple[str, int], float] = {}

    try:
        with detections_path.open("a", encoding="utf-8") as output:
            for result_index, result in enumerate(results):
                timestamp = result_index * stride / source_fps
                annotated = result.plot()

                while (
                    motion_index + 1 < len(motion_samples)
                    and float(motion_samples[motion_index + 1].get("time", 0.0)) <= timestamp
                ):
                    motion_index += 1
                motion_score = (
                    float(motion_samples[motion_index].get("score", 0.0))
                    if motion_samples else 0.0
                )

                height, width = annotated.shape[:2]
                if writer is None:
                    writer = cv2.VideoWriter(
                        str(silent_preview),
                        cv2.VideoWriter_fourcc(*"mp4v"),
                        output_fps,
                        (width, height),
                    )
                    if not writer.isOpened():
                        raise RuntimeError(f"Could not open preview writer: {silent_preview}")

                motion_active = motion_score >= 0.025
                banner_color = (0, 0, 220) if motion_active else (45, 45, 45)
                cv2.rectangle(annotated, (0, 0), (width, 42), banner_color, -1)
                cv2.putText(
                    annotated,
                    f"{timestamp_srt(timestamp)[:-4]}  MOTION={motion_score:.3f}  "
                    f"{'ACTIVE' if motion_active else 'inactive'}",
                    (12, 29),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.72,
                    (255, 255, 255),
                    2,
                    cv2.LINE_AA,
                )
                writer.write(annotated)

                boxes = result.boxes
                if boxes is None:
                    continue
                ids = boxes.id.int().cpu().tolist() if boxes.id is not None else [-1] * len(boxes)
                classes = boxes.cls.int().cpu().tolist()
                confidences = boxes.conf.cpu().tolist()
                coordinates = boxes.xyxy.cpu().tolist()
                for track_id, class_id, confidence, xyxy in zip(ids, classes, confidences, coordinates):
                    label = str(model.names[int(class_id)])
                    record = {
                        "time": timestamp,
                        "track_id": int(track_id),
                        "class_id": int(class_id),
                        "label": label,
                        "confidence": float(confidence),
                        "xyxy": [round(float(value), 2) for value in xyxy],
                    }
                    output.write(json.dumps(record, ensure_ascii=False) + "\n")
                    key = (label, int(track_id))
                    if timestamp - last_seen.get(key, -999.0) >= 1.0:
                        events.append({
                            "start": timestamp,
                            "end": timestamp + max(1.5, stride / source_fps),
                            "kind": "object",
                            "label": label,
                            "confidence": float(confidence),
                            "metadata": record,
                        })
                        last_seen[key] = timestamp
    finally:
        if writer is not None:
            writer.release()
        results = None
        model = None
        _release_cuda()

    if silent_preview.is_file() and silent_preview.stat().st_size:
        run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(silent_preview),
            "-i", str(source),
            "-map", "0:v:0", "-map", "1:a?",
            "-c:v", "libx264", "-preset", "fast", "-crf", "18",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            "-shortest", str(final_preview),
        ])
        silent_preview.unlink(missing_ok=True)

    json_dump(work_dir / "object-events.json", events)
    return events


def add_events(conn: sqlite3.Connection, media_id: int, events: Iterable[dict[str, Any]]) -> None:
    rows = []
    for event in events:
        rows.append((
            media_id,
            float(event["start"]),
            float(event["end"]),
            str(event.get("kind", "analysis")),
            str(event.get("label", "event")),
            event.get("confidence"),
            json.dumps(event.get("metadata", {}), ensure_ascii=False),
        ))
    conn.executemany(
        "INSERT INTO events(media_id, start, end, kind, label, confidence, metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )


def add_transcript(conn: sqlite3.Connection, media_id: int, segments: Iterable[dict[str, Any]]) -> None:
    rows = []
    for segment in segments:
        confidence = None
        if segment.get("words"):
            probabilities = [w.get("probability") for w in segment["words"] if w.get("probability") is not None]
            if probabilities:
                confidence = sum(probabilities) / len(probabilities)
        rows.append((
            media_id,
            float(segment["start"]),
            float(segment["end"]),
            str(segment["text"]),
            confidence,
            segment.get("speaker"),
            segment.get("sentiment_label"),
            segment.get("sentiment_score"),
        ))
    conn.executemany(
        """
        INSERT INTO transcript(media_id, start, end, text, confidence, speaker, sentiment_label, sentiment_score)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def add_transcript_words(
    conn: sqlite3.Connection,
    media_id: int,
    segments: Iterable[dict[str, Any]],
) -> None:
    rows = []
    for segment in segments:
        segment_start = float(segment["start"])
        for word in segment.get("words") or []:
            start = word.get("start")
            end = word.get("end")
            token = str(word.get("word") or "")
            if start is None or end is None or not token.strip():
                continue
            rows.append((
                media_id,
                segment_start,
                float(start),
                float(end),
                token,
                word.get("probability"),
            ))
    conn.executemany(
        """
        INSERT INTO transcript_words(
            media_id, segment_start, start, end, word, probability
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def merge_review_intervals(events: list[dict[str, Any]], duration: float) -> list[dict[str, Any]]:
    intervals = []
    for event in events:
        start = max(0.0, float(event["start"]) - 5.0)
        end = min(duration, float(event["end"]) + 8.0) if duration else float(event["end"]) + 8.0
        intervals.append({"start": start, "end": max(start, end), "reasons": [event.get("label", "event")]})
    intervals.sort(key=lambda item: item["start"])
    merged: list[dict[str, Any]] = []
    for interval in intervals:
        if not merged or interval["start"] > merged[-1]["end"] + 10.0:
            merged.append(interval)
        else:
            merged[-1]["end"] = max(merged[-1]["end"], interval["end"])
            merged[-1]["reasons"] = sorted(set(merged[-1]["reasons"] + interval["reasons"]))
    return merged


def discover(source_dir: Path) -> list[Path]:
    candidates: list[Path] = []
    if source_dir.is_file() and source_dir.suffix.lower() in MEDIA_EXTENSIONS:
        candidates.append(source_dir)
    elif source_dir.is_dir():
        candidates.extend(
            path
            for path in source_dir.rglob("*")
            if path.is_file() and path.suffix.lower() in MEDIA_EXTENSIONS
        )

    derived_value = os.environ.get("OPHANIM_AV_DERIVED", "").strip()
    if derived_value:
        registry_path = Path(derived_value).expanduser() / "intake-sources.json"
        if registry_path.is_file():
            try:
                registry = json.loads(registry_path.read_text(encoding="utf-8"))
                for entry in registry if isinstance(registry, list) else []:
                    raw_path = entry.get("path") if isinstance(entry, dict) else None
                    if not raw_path:
                        continue
                    candidate = Path(str(raw_path)).expanduser()
                    if candidate.is_file() and candidate.suffix.lower() in MEDIA_EXTENSIONS:
                        candidates.append(candidate)
            except Exception as error:
                logging.warning("Could not read intake registry %s: %s", registry_path, error)

    unique: dict[str, Path] = {}
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        unique[str(resolved)] = resolved
    return sorted(unique.values(), key=lambda item: str(item).casefold())


def package_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    try:
        from importlib.metadata import version
        for package in [
            "faster-whisper", "ctranslate2", "ultralytics", "torch", "torchvision",
            "opencv-python-headless", "scenedetect", "transformers", "python-vlc", "PySide6",
            "pyannote.audio",
        ]:
            with contextlib.suppress(Exception):
                versions[package] = version(package)
    except Exception:
        pass
    return versions


def system_manifest() -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "created_at": now_iso(),
        "python": sys.version,
        "platform": sys.platform,
        "packages": package_versions(),
    }
    for name, command in {
        "ffmpeg": ["ffmpeg", "-version"],
        "ffprobe": ["ffprobe", "-version"],
        "vlc": ["vlc", "--version"],
        "nvidia_smi": ["nvidia-smi"],
    }.items():
        try:
            result = run(command, capture=True, check=False)
            manifest[name] = (result.stdout or result.stderr).splitlines()[:20]
        except Exception as error:
            manifest[name] = {"error": str(error)}
    return manifest


def gpu_device() -> tuple[str, str]:
    try:
        import torch
        if torch.cuda.is_available():
            return "cuda", os.environ.get("WHISPER_COMPUTE_TYPE", "int8_float16")
    except Exception:
        pass
    return "cpu", os.environ.get("WHISPER_CPU_COMPUTE_TYPE", "int8")


def process_media(
    conn: sqlite3.Connection,
    source: Path,
    derived: Path,
    args: argparse.Namespace,
    device: str,
    compute_type: str,
    hf_token: str | None,
) -> None:
    media_started_at = time.perf_counter()
    logging.info("Indexing %s", source)
    digest = sha256_file(source)
    duplicate = conn.execute(
        """
        SELECT id, source_path, status
        FROM media
        WHERE sha256=? AND source_path<>?
        ORDER BY CASE status
            WHEN 'complete' THEN 0
            WHEN 'processing' THEN 1
            WHEN 'failed' THEN 2
            ELSE 3
        END, id
        LIMIT 1
        """,
        (digest, str(source)),
    ).fetchone()
    if duplicate and not args.force:
        conn.execute(
            """
            INSERT INTO media_aliases(source_path, sha256, media_id, canonical_path, added_at)
            VALUES(?,?,?,?,?)
            ON CONFLICT(source_path) DO UPDATE SET
                sha256=excluded.sha256,
                media_id=excluded.media_id,
                canonical_path=excluded.canonical_path,
                added_at=excluded.added_at
            """,
            (str(source), digest, int(duplicate["id"]), str(duplicate["source_path"]), now_iso()),
        )
        conn.commit()
        logging.info(
            "Duplicate SHA-256 already cataloged; skipping %s; canonical source is %s",
            source,
            duplicate["source_path"],
        )
        return
    probe = ffprobe(source)
    source_duration = duration_from_probe(probe)
    source_fps = fps_from_probe(probe) or 30.0
    work_dir = derived / "items" / digest[:2] / digest
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(work_dir, 0o700)

    existing = conn.execute(
        "SELECT id, sha256, status, size_bytes, mtime_ns FROM media WHERE source_path = ?",
        (str(source),),
    ).fetchone()
    stat = source.stat()
    if (
        existing and not args.force and existing["sha256"] == digest and existing["status"] == "complete"
        and existing["size_bytes"] == stat.st_size and existing["mtime_ns"] == stat.st_mtime_ns
    ):
        logging.info("Already complete; skipping %s", source)
        return

    media_id = upsert_media(conn, source, digest, probe, work_dir)
    manifest = {
        "source_path": str(source),
        "sha256": digest,
        "size_bytes": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "indexed_at": now_iso(),
        "ffprobe": probe,
        "analysis": {
            "whisper_model": args.whisper_model,
            "object_model": args.object_model,
            "device": device,
            "compute_type": compute_type,
            "object_stride": args.object_stride,
            "source_fps": source_fps,
            "source_duration": source_duration,
        },
    }
    json_dump(work_dir / "manifest.json", manifest)
    (work_dir / "source.sha256").write_text(f"{digest}  {source}\n", encoding="utf-8")

    all_events: list[dict[str, Any]] = []
    segments: list[dict[str, Any]] = []
    wav_path = work_dir / "audio-16k-mono.wav"
    performance: dict[str, Any] = {"stages": {}}

    def stage(name: str, func, *stage_args, **stage_kwargs):
        started = time.perf_counter()
        try:
            return func(*stage_args, **stage_kwargs)
        finally:
            performance["stages"][name] = elapsed_seconds(started)

    if not args.skip_transcription:
        stage("extract_audio", extract_audio, source, wav_path)

    if not args.skip_transcription:
        try:
            segments, _ = stage(
                "transcribe",
                transcribe,
                wav_path, work_dir, args.whisper_model, device, compute_type
            )
        except Exception as error:
            if device == "cuda" and "out of memory" in str(error).lower():
                logging.warning(
                    "Whisper CUDA OOM; retrying this file on CPU with int8"
                )
                _release_cuda()
                segments, _ = stage(
                    "transcribe_cpu_fallback",
                    transcribe,
                    wav_path, work_dir, args.whisper_model, "cpu", "int8"
                )
            else:
                raise
        if not args.skip_sentiment and segments:
            try:
                stage("sentiment", apply_sentiment, segments, device)
            except Exception:
                logging.exception("Sentiment analysis failed; continuing")
        if args.diarize and hf_token:
            try:
                turns = stage("diarize", diarize, wav_path, work_dir, hf_token, device)
                assign_speakers(segments, turns)
            except Exception:
                logging.exception("Speaker diarization failed; continuing")
        stage("write_subtitles", write_subtitles, work_dir, segments)
        all_events.extend({
            "start": segment["start"],
            "end": segment["end"],
            "kind": "speech",
            "label": "speech",
            "confidence": None,
            "metadata": {"text": segment["text"], "speaker": segment.get("speaker")},
        } for segment in segments)

    if video_stream(probe):
        if not args.skip_scenes:
            try:
                scenes = stage("detect_scenes", detect_scenes, source, work_dir)
                all_events.extend({
                    "start": scene["start"], "end": min(scene["start"] + 1.0, scene["end"]),
                    "kind": "scene", "label": "scene-change", "confidence": None,
                    "metadata": scene,
                } for scene in scenes[1:])
            except Exception:
                logging.exception("Scene detection failed; continuing")
        if not args.skip_motion:
            try:
                motion = stage("detect_motion", compensated_motion, source, work_dir)
                all_events.extend({
                    "start": item["start"], "end": item["end"], "kind": "motion",
                    "label": item["label"], "confidence": item.get("confidence"), "metadata": item,
                } for item in motion)
            except Exception:
                logging.exception("Motion analysis failed; continuing")
        if not args.skip_objects:
            try:
                objects = stage(
                    "detect_objects",
                    detect_objects,
                    source, work_dir, args.object_model, device,
                    source_fps, args.object_stride,
                )
                all_events.extend(objects)
            except Exception as error:
                if device == "cuda" and "out of memory" in str(error).lower():
                    logging.warning(
                        "Object tracking CUDA OOM; retrying this file on CPU"
                    )
                    _release_cuda()
                    try:
                        objects = stage(
                            "detect_objects_cpu_fallback",
                            detect_objects,
                            source, work_dir, f"cpu::{args.object_model}", "cpu",
                            source_fps, args.object_stride,
                        )
                        all_events.extend(objects)
                    except Exception:
                        logging.exception("CPU object tracking fallback failed; continuing")
                else:
                    logging.exception("Object tracking failed; continuing")

    review_intervals = merge_review_intervals(all_events, source_duration)
    json_dump(work_dir / "review-intervals.json", review_intervals)
    performance["segments"] = len(segments)
    performance["events"] = len(all_events)
    performance["source_fps"] = source_fps
    performance["source_duration"] = source_duration
    performance["total"] = elapsed_seconds(media_started_at)
    manifest["analysis"]["performance"] = performance
    json_dump(work_dir / "performance-metrics.json", performance)
    json_dump(work_dir / "manifest.json", manifest)
    # The player needs the SQLite writer for bookmarks, corrections and speaker labels.
    # Keep native inference, file I/O and possible pauses outside this transaction.
    with conn:
        if not args.skip_transcription:
            add_transcript(conn, media_id, segments)
            add_transcript_words(conn, media_id, segments)
        add_events(conn, media_id, all_events)
        conn.execute("UPDATE media SET status='complete', error=NULL, indexed_at=? WHERE id=?", (now_iso(), media_id))
    logging.info("Complete %s", source)


def check_source(source, before):
    current = source.stat()
    if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (
        before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns
    ):
        raise RuntimeError("Source changed while indexing. Run the command again.")


def register_copy(conn, source, before, digest, media_id, canonical):
    conn.execute("INSERT OR REPLACE INTO review_sources(path,mtime_ns) VALUES (?,?)",
                 (str(source), before.st_mtime_ns))
    if str(source) == canonical:
        conn.execute("DELETE FROM media_aliases WHERE source_path=?", (canonical,))
    else:
        conn.execute("""
            INSERT OR REPLACE INTO media_aliases(source_path,sha256,media_id,canonical_path,added_at)
            VALUES (?,?,?,?,?)
        """, (str(source), digest, media_id, canonical, now_iso()))


def write_review_intervals(conn, media_id, duration, destination):
    """Write the review leads currently attached to this item as timed intervals."""
    events = [
        {"start": row["start"], "end": row["end"], "label": row["label"]}
        for row in conn.execute(
            "SELECT start, end, label FROM events WHERE media_id=? ORDER BY start, end, id", (media_id,)
        )
    ]
    json_dump(destination, merge_review_intervals(events, duration))


@contextlib.contextmanager
def speech_update(conn, work, stage, previous, keep_previous):
    """Publish the timed files alongside the index and retain prior explicit retries."""
    with tempfile.TemporaryDirectory(prefix=".previous-speech-", dir=work) as scratch:
        backup = Path(scratch)
        if keep_previous and previous is not None:
            history = work / "transcript-history"
            history.mkdir(mode=0o700, exist_ok=True)
            prefix = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
            backup = Path(tempfile.mkdtemp(prefix=prefix, dir=history))
            with (backup / "previous-index.jsonl").open("w", encoding="utf-8") as out:
                out.write(json.dumps({"media": dict(previous)}) + "\n")
                for table in ("transcript", "transcript_words", "events"):
                    sql = f"SELECT * FROM {table} WHERE media_id=?"
                    if table == "events":
                        sql += " AND kind='speech'"
                    for row in conn.execute(sql, (previous["id"],)):
                        out.write(json.dumps({table: dict(row)}, ensure_ascii=False) + "\n")
        replaced = []
        try:
            with conn:
                yield
                for artifact in sorted(stage.iterdir()):
                    target = work / artifact.name
                    if target.exists():
                        shutil.copy2(target, backup / target.name)
                    os.replace(artifact, target)
                    replaced.append(target)
        except BaseException:
            for target in reversed(replaced):
                old = backup / target.name
                if old.exists():
                    shutil.copy2(old, target)
                else:
                    target.unlink(missing_ok=True)
            raise


def write_translation(stage, original, segments, language, target, digest, *, wav=None, model=None):
    """Write independent tracks, leaving source text and word timing in the catalog."""
    if not target:
        return
    if target not in TRANSLATION_CODES or not segments:
        raise ValueError("There is no translatable speech or the requested subtitle language is unavailable.")
    if mt_code(language) == target:
        logging.info("Source speech already matches the requested subtitle language.")
        return
    stem = f"translation.{target}"
    if target == "en" and wav is not None:
        logging.info("Translating speech into English with Whisper")
        translated, _ = transcribe(wav, stage, model, "cpu", "int8", language=language, task="translate")
        engine = f"Whisper {model}"
    else:
        logging.info("Translating timed text from %s to %s", language, target)
        translated = translate_segments(segments, language, target)
        _, engine = translation_model(language, target)
    if not translated:
        raise ValueError("Translation returned no speech. The previous transcript was kept.")
    write_subtitles(stage, translated, stem)
    json_dump(stage / f"{stem}.meta.json", {
        "source": language, "target": target, "model": engine, "automatic": True,
        "source_sha256": digest, "created": now_iso(),
        "source_srt_sha256": sha256_file(original) if original.is_file() else None,
        "source_cues_sha256": cue_digest(segments),
    })


def index_one(conn, source, derived, model, *, retry_empty=False, retry=False,
              language=None, subtitle_language=None, translate_existing=False):
    """Index speech for exactly one path. Never discover other sources or initialize CUDA."""
    init_review(conn)
    before = source.stat()
    digest = sha256_file(source)

    check_source(source, before)
    matches = conn.execute("""
        SELECT * FROM media WHERE sha256=? ORDER BY (source_path=?) DESC,
            (id IN (SELECT media_id FROM media_aliases WHERE source_path=? AND sha256=?)) DESC, id
    """, (digest, str(source), str(source), digest)).fetchall()
    row = None
    explicit = retry or (language and language != "auto" and not translate_existing)
    for match in ([] if explicit else matches):
        if not translate_existing and match["status"] not in ("complete", "transcribed"):
            continue
        has_segments = conn.execute("SELECT 1 FROM transcript WHERE media_id=? LIMIT 1", (match["id"],)).fetchone()
        directory = Path(match["work_dir"])
        if has_segments or (not retry_empty and (directory / "transcription-metadata.json").is_file()
                            and (directory / "transcript.json").is_file()
                            and (directory / "transcript.json").stat().st_size <= 3
                            and json.loads((directory / "transcript.json").read_text()) == []):
            row = match
            break

    if translate_existing and row is None:
        raise ValueError("There is no saved transcript for this file. Choose Transcribe with Whisper.")
    if row is not None:
        if subtitle_language:
            work = Path(row["work_dir"])
            work.mkdir(parents=True, exist_ok=True, mode=0o700)
            saved = language_metadata(work)
            spoken = language if language and language != "auto" else saved.get("language")
            if not spoken or spoken == "mixed" or (language == "auto" and saved.get("requested_language") == "mixed"):
                raise ValueError("Choose the language of the saved transcript to translate it.")
            segments = conn.execute("SELECT start,end,text FROM transcript WHERE media_id=? ORDER BY start,id",
                                    (row["id"],)).fetchall()
            with tempfile.TemporaryDirectory(prefix=".translation-", dir=work) as staging:
                stage = Path(staging)
                write_translation(stage, work / "transcript.srt", segments, spoken, subtitle_language, digest)
                check_source(source, before)
                with speech_update(conn, work, stage, row, (work / f"translation.{subtitle_language}.srt").exists()):
                    register_copy(conn, source, before, digest, row["id"], row["source_path"])
            return
        with conn:
            register_copy(conn, source, before, digest, row["id"], row["source_path"])
        logging.info("Linked existing speech index for %s (SHA-256 %s)", source, digest)
        return

    existing = matches[0] if matches else None
    work = Path(existing["work_dir"]) if existing else derived / "items" / digest[:2] / digest
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    probe = ffprobe(source)
    if not any(stream.get("codec_type") == "audio" for stream in probe.get("streams", [])):
        raise ValueError("Recording has no audio track to transcribe")
    logging.info("Transcribing one file on CPU: %s", source)
    with tempfile.TemporaryDirectory(prefix=".speech-", dir=work) as staging:
        stage = Path(staging)
        audio = stage / "audio.wav"
        extract_audio(source, audio)
        segments, metadata = transcribe(audio, stage, model, "cpu", "int8", language=language)
        if existing and not segments and conn.execute(
            "SELECT 1 FROM transcript WHERE media_id=? LIMIT 1", (existing["id"],)
        ).fetchone():
            raise ValueError("No speech was found. The previous transcript was kept.")
        write_subtitles(stage, segments)
        spoken = "mixed" if language == "mixed" else metadata.get("language")
        write_translation(stage, stage / "transcript.srt", segments, spoken, subtitle_language,
                          digest, wav=audio, model=model)
        audio.unlink()
        json_dump(stage / "speech-index.json", {
            "source_path": str(source), "sha256": digest, "size_bytes": before.st_size,
            "mtime_ns": before.st_mtime_ns, "indexed_at": now_iso(), "transcription": metadata,
        })
        check_source(source, before)
        with speech_update(conn, work, stage, existing, bool(explicit)):
            if existing:
                media_id = existing["id"]
                canonical = existing["source_path"]
                conn.execute("DELETE FROM transcript WHERE media_id=?", (media_id,))
                conn.execute("DELETE FROM transcript_words WHERE media_id=?", (media_id,))
                conn.execute("DELETE FROM events WHERE media_id=? AND kind='speech'", (media_id,))
            else:
                media_id = upsert_media(conn, source, digest, probe, work, commit=False)
                canonical = str(source)
            add_transcript(conn, media_id, segments)
            add_transcript_words(conn, media_id, segments)
            add_events(conn, media_id, ({"start": segment["start"], "end": segment["end"], "kind": "speech",
                                        "label": "speech"} for segment in segments))
            write_review_intervals(conn, media_id, duration_from_probe(probe), stage / "review-intervals.json")
            conn.execute("""
                UPDATE media SET status=CASE WHEN status='complete' THEN status ELSE 'transcribed' END,
                    duration=CASE WHEN media_type='audio' THEN ? ELSE duration END,
                    error=NULL, indexed_at=? WHERE id=?
            """, (metadata["duration"], now_iso(), media_id))
            register_copy(conn, source, before, digest, media_id, canonical)
    logging.info("Indexed %s with %d timed segments", source, len(segments))


def object_frames(source, stride):
    """Yield oriented photos or sampled video frames with presentation timestamps."""
    if source.suffix.lower() in IMAGE_EXTENSIONS:
        from PIL import ImageOps
        from image_fingerprint import open_photo
        with open_photo(source) as photo:
            yield 0.0, ImageOps.exif_transpose(photo).convert("RGB")
        return
    import av
    with av.open(str(source)) as container:
        stream = next((s for s in container.streams.video if not (s.disposition & av.stream.Disposition.attached_pic)), None)
        if stream is None:
            raise ValueError("No video track")
        origin = container.start_time / av.time_base if container.start_time is not None else None
        for number, frame in enumerate(container.decode(stream)):
            if frame.time is None:
                raise ValueError("Video frame has no presentation timestamp")
            if origin is None:
                origin = frame.time
            if number % stride == 0:
                yield max(0.0, frame.time - origin), frame.to_image()


def local_detector(model_name):
    from ultralytics import YOLO
    name = "yolo11s.pt" if model_name == "auto" else model_name
    model = Path(name).expanduser()
    if not model.is_absolute():
        cached = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
        configured = os.environ.get("OPHANIM_AV_MODEL_DIR", "").strip()
        app_dir = os.environ.get("OPHANIM_AV_APP_DIR", "").strip()
        candidates = tuple(
            candidate for candidate in (
                Path(configured).expanduser() / model if configured else None,
                Path(app_dir).expanduser() / model if app_dir else None,
                Path(__file__).resolve().parent / model,
                cached / "ophanim-av/models/ultralytics" / model,
            ) if candidate is not None
        )
        model = next((p for p in candidates if p.is_file()), candidates[0])
    if not model.is_file():
        raise ValueError(
            f"Local detection weights unavailable: {model}. "
            "Set YOLO_MODEL to an absolute local weights path or OPHANIM_AV_MODEL_DIR."
        )
    return YOLO(str(model)), model


def index_objects(conn, source, derived, args, detectors):
    import cv2
    from PIL import Image
    before = source.stat()
    digest = sha256_file(source)
    check_source(source, before)
    matches = conn.execute("SELECT * FROM media WHERE sha256=? ORDER BY (source_path=?) DESC, id",
                           (digest, str(source))).fetchall()
    for row in matches:
        directory = Path(row["work_dir"])
        previous = directory / "object-index.json"
        reusable = False
        if previous.is_file():
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                info = json.loads(previous.read_text())
                count = conn.execute("SELECT COUNT(*) FROM events WHERE media_id=? AND kind='object'",
                                     (row["id"],)).fetchone()[0]
                reusable = (info["sha256"] == digest and count == info["detections"]
                            and (source.suffix.lower() not in IMAGE_EXTENSIONS
                                 or (directory / "detected-image.jpg").is_file())
                            and (source.suffix.lower() not in VIDEO_EXTENSIONS
                                 or (directory / "annotated-preview.mp4").is_file()))
        elif row["status"] == "complete" and (directory / "object-events.json").is_file():
            reusable = True
        if reusable:
            with conn:
                register_copy(conn, source, before, digest, row["id"], row["source_path"])
            return
    existing = matches[0] if matches else None
    work = Path(existing["work_dir"]) if existing else derived / "items" / digest[:2] / digest
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    image = source.suffix.lower() in IMAGE_EXTENSIONS
    probe = {} if image else ffprobe(source)
    if not detectors:
        detectors.append(local_detector(args.object_model))
    model, weights = detectors[0]
    stride = max(1, args.object_stride)
    with tempfile.TemporaryDirectory(prefix=".objects-", dir=work) as temporary:
        stage = Path(temporary)
        events = stage / "detections.jsonl"
        frames = detections = 0
        writer = None
        silent_preview = stage / "annotated-preview.silent.mp4"
        try:
            with events.open("w", encoding="utf-8") as output:
                for at, frame in object_frames(source, stride):
                    result = model.predict(frame, device="cpu", verbose=False, save=False, conf=0.25)[0]
                    annotated = result.plot()
                    frames += 1
                    if image:
                        Image.fromarray(annotated[..., ::-1]).save(stage / "detected-image.jpg", quality=90)
                    elif writer is None:
                        height, width = annotated.shape[:2]
                        output_fps = max(1.0, fps_from_probe(probe) / stride)
                        writer = cv2.VideoWriter(
                            str(silent_preview), cv2.VideoWriter_fourcc(*"mp4v"), output_fps, (width, height),
                        )
                        if not writer.isOpened():
                            raise RuntimeError("Could not create annotated video preview")
                    if writer is not None:
                        writer.write(annotated)
                    for box in result.boxes.data.tolist():
                        x1, y1, x2, y2, confidence, cls = box
                        label = result.names[int(cls)]
                        metadata = {"xyxy": [x1, y1, x2, y2], "width": frame.width, "height": frame.height}
                        output.write(json.dumps([at, label, confidence, metadata]) + "\n")
                        detections += 1
        finally:
            if writer is not None:
                writer.release()
        if not frames:
            raise ValueError("No decodable image or video frames")
        if silent_preview.is_file() and silent_preview.stat().st_size:
            run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(silent_preview), "-i", str(source),
                "-map", "0:v:0", "-map", "1:a?", "-c:v", "libx264", "-preset", "fast",
                "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                "-shortest", str(stage / "annotated-preview.mp4"),
            ])
            silent_preview.unlink(missing_ok=True)
        json_dump(stage / "object-index.json", {
            "source_path": str(source), "sha256": digest, "model": weights.name,
            "model_sha256": sha256_file(weights), "device": "cpu", "confidence_threshold": 0.25,
            "sample_stride": 1 if image else stride, "frames_examined": frames,
            "detections": detections, "annotated_preview": not image and (stage / "annotated-preview.mp4").is_file(),
            "indexed_at": now_iso(),
        })
        check_source(source, before)
        with conn:
            media_id = existing["id"] if existing else upsert_media(conn, source, digest, probe, work, commit=False)
            conn.execute("DELETE FROM events WHERE media_id=? AND kind='object'", (media_id,))
            with events.open(encoding="utf-8") as handle:
                conn.executemany("""
                    INSERT INTO events(media_id,start,end,kind,label,confidence,metadata_json)
                    VALUES(?,?,?,'object',?,?,?)
                """, ((media_id, at, at, label, conf, json.dumps(meta))
                      for at, label, conf, meta in map(json.loads, handle)))
            write_review_intervals(conn, media_id, duration_from_probe(probe), stage / "review-intervals.json")
            conn.execute("""UPDATE media SET status=CASE WHEN status IN ('complete','transcribed')
                         THEN status ELSE 'detected' END, media_type=?, indexed_at=? WHERE id=?""",
                         ("image" if image else "video", now_iso(), media_id))
            register_copy(conn, source, before, digest, media_id, existing["source_path"] if existing else str(source))
            for artifact in stage.iterdir():
                os.replace(artifact, work / artifact.name)


def index_video_context(conn, source, derived):
    """Record scene-change and camera-compensated motion leads for one video.

    These measurements are local automated observations. They identify review
    points; they do not identify a person, establish an event, or establish
    the meaning of conduct within a recording.
    """
    if source.suffix.lower() not in VIDEO_EXTENSIONS:
        return
    before = source.stat()
    digest = sha256_file(source)
    check_source(source, before)
    matches = conn.execute(
        "SELECT * FROM media WHERE sha256=? ORDER BY (source_path=?) DESC, id",
        (digest, str(source)),
    ).fetchall()
    existing = matches[0] if matches else None
    work = Path(existing["work_dir"]) if existing else derived / "items" / digest[:2] / digest
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    probe = ffprobe(source)
    with tempfile.TemporaryDirectory(prefix=".context-", dir=work) as temporary:
        stage = Path(temporary)
        scenes = detect_scenes(source, stage)
        motion = compensated_motion(source, stage)
        events = [
            {
                "start": scene["start"], "end": min(scene["start"] + 1.0, scene["end"]),
                "kind": "scene", "label": "scene-change", "confidence": None, "metadata": scene,
            }
            for scene in scenes[1:]
        ]
        events.extend(
            {
                "start": item["start"], "end": item["end"], "kind": "motion",
                "label": item["label"], "confidence": item.get("confidence"), "metadata": item,
            }
            for item in motion
        )
        json_dump(stage / "av-context-index.json", {
            "source_path": str(source), "sha256": digest, "size_bytes": before.st_size,
            "mtime_ns": before.st_mtime_ns, "indexed_at": now_iso(),
            "scene_detector": {"type": "PySceneDetect AdaptiveDetector", "adaptive_threshold": 3.0, "min_scene_len": 15},
            "motion_detector": {
                "type": "OpenCV ORB feature matching with RANSAC alignment",
                "sample_seconds": 0.5, "active_score_threshold": 0.025,
            },
            "scene_changes": len(scenes[1:]), "motion_intervals": len(motion),
        })
        check_source(source, before)
        with conn:
            media_id = existing["id"] if existing else upsert_media(conn, source, digest, probe, work, commit=False)
            conn.execute("DELETE FROM events WHERE media_id=? AND kind IN ('scene', 'motion')", (media_id,))
            add_events(conn, media_id, events)
            write_review_intervals(conn, media_id, duration_from_probe(probe), stage / "review-intervals.json")
            conn.execute(
                """UPDATE media SET status=CASE WHEN status IN ('complete', 'transcribed') THEN status ELSE 'reviewed' END,
                   media_type='video', error=NULL, indexed_at=? WHERE id=?""",
                (now_iso(), media_id),
            )
            register_copy(conn, source, before, digest, media_id, existing["source_path"] if existing else str(source))
            for artifact in stage.iterdir():
                os.replace(artifact, work / artifact.name)


def index_sounds(conn, source, derived):
    """Store separate sound leads without replacing transcript or visual detections."""
    from sound_events import detect

    before = source.stat()
    digest = sha256_file(source)
    check_source(source, before)
    previous = conn.execute(
        "SELECT * FROM media WHERE sha256=? ORDER BY (source_path=?) DESC, id LIMIT 1",
        (digest, str(source)),
    ).fetchone()
    probe = ffprobe(source)
    if not any(stream.get("codec_type") == "audio" for stream in probe.get("streams", [])):
        return
    work = Path(previous["work_dir"]) if previous else derived / "items" / digest[:2] / digest
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    events, settings = detect(source)
    check_source(source, before)
    with tempfile.TemporaryDirectory(prefix=".sounds-", dir=work) as temporary:
        stage = Path(temporary)
        json_dump(stage / "sound-index.json", {
            "source_path": str(source), "sha256": digest, "size_bytes": before.st_size,
            "mtime_ns": before.st_mtime_ns, "indexed_at": now_iso(), "detector": settings,
            "events": events,
        })
        with conn:
            media_id = previous["id"] if previous else upsert_media(conn, source, digest, probe, work, commit=False)
            conn.execute("DELETE FROM events WHERE media_id=? AND kind IN ('cry','loud')", (media_id,))
            add_events(conn, media_id, events)
            write_review_intervals(conn, media_id, duration_from_probe(probe), stage / "review-intervals.json")
            conn.execute("""UPDATE media SET indexed_at=?,
                         status=CASE WHEN status='processing' THEN 'reviewed' ELSE status END WHERE id=?""",
                         (now_iso(), media_id))
            register_copy(conn, source, before, digest, media_id, previous["source_path"] if previous else str(source))
            for artifact in stage.iterdir():
                os.replace(artifact, work / artifact.name)


def requested_analyses(args):
    if args.analysis:
        return set(args.analysis)
    return {
        "catalog": set(), "speech": {"speech"}, "objects": {"objects"},
        "both": {"speech", "objects"}, "context": {"context"},
        "review": {"speech", "objects", "context"},
    }.get(args.task or "catalog", set())


def process_drop(conn, inputs, derived, args):
    init_review(conn)
    paths = {}
    errors = []

    def collect(path):
        if path.suffix.lower() in LIBRARY_EXTENSIONS and path.is_file():
            paths[path.resolve()] = None

    for selected in inputs:
        if selected.is_dir():
            for root, _, files in selected.walk(on_error=lambda exc: errors.append(str(exc))):
                for name in files:
                    collect(root / name)
        elif selected.is_file():
            collect(selected)
        else:
            errors.append(f"Unavailable: {selected}")
    analyses = requested_analyses(args)
    detectors = []
    analyzed = 0
    cataloged = 0
    for number, path in enumerate(paths, 1):
        print(f"[{number}/{len(paths)}] {path.name}", flush=True)
        try:
            with conn:
                conn.execute("INSERT OR IGNORE INTO review_sources(path,mtime_ns) VALUES(?,?)",
                             (str(path), path.stat().st_mtime_ns))
            cataloged += 1
            ext = path.suffix.lower()
            speech = "speech" in analyses and ext in MEDIA_EXTENSIONS
            objects = "objects" in analyses and ext in VIDEO_EXTENSIONS | IMAGE_EXTENSIONS
            context = "context" in analyses and ext in VIDEO_EXTENSIONS
            sounds = "sounds" in analyses and ext in MEDIA_EXTENSIONS
            if (speech or sounds) and ext in VIDEO_EXTENSIONS:
                if not any(s.get("codec_type") == "audio" for s in ffprobe(path).get("streams", [])):
                    speech = sounds = False
                    print(f"[{number}/{len(paths)}] Skipped sound analysis · no audio track", flush=True)
            failures = []
            if speech:
                try:
                    index_one(conn, path, derived, args.whisper_model, language=args.language,
                              subtitle_language=args.subtitle_language)
                except Exception as error:
                    failures.append(f"speech: {error}")
            if objects:
                try:
                    index_objects(conn, path, derived, args, detectors)
                except Exception as error:
                    failures.append(f"objects: {error}")
            if context:
                try:
                    index_video_context(conn, path, derived)
                except Exception as error:
                    failures.append(f"context: {error}")
            if sounds:
                try:
                    index_sounds(conn, path, derived)
                except Exception as error:
                    failures.append(f"sounds: {error}")
            if failures:
                raise RuntimeError(", ".join(failures))
            analyzed += bool(speech or objects or context or sounds)
        except Exception as error:
            errors.append(f"{path.name}: {error}")
    for error in errors:
        print(error, file=sys.stderr, flush=True)
    print(f"{cataloged} cataloged · {analyzed} analyzed or reused · {len(errors)} errors", flush=True)
    return int(bool(errors))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local ophanim media transcription and vision indexer")
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--prune-missing", action="store_true", help="Reconcile missing videos and exit")
    parser.add_argument("--dry-run", action="store_true", help="Preview missing-video cleanup and exit")
    inputs.add_argument("--dropped-files", action="store_true", help="Read a JSON list of dropped paths from stdin")
    parser.add_argument("--task", choices=("catalog", "speech", "objects", "both", "context", "review"))
    parser.add_argument(
        "--analysis", action="append", choices=("speech", "objects", "context", "sounds"),
        help="Run one local analysis stage; repeat for multiple stages",
    )
    inputs.add_argument("--file", type=Path, help="Index speech for just this file on CPU, or reuse a matching transcript")
    parser.add_argument("--source", type=Path, default=Path(os.environ.get("OPHANIM_AV_SOURCE", ".")))
    parser.add_argument("--derived", type=Path, default=Path(os.environ.get("OPHANIM_AV_DERIVED", "./derived")))
    parser.add_argument("--whisper-model", default=os.environ.get("WHISPER_MODEL", "large-v3"))
    parser.add_argument("--language", choices=MODES, metavar="CODE",
                        help="Whisper language code, auto, or mixed for detection per window")
    parser.add_argument("--subtitle-language", choices=TRANSLATION_CODES, metavar="CODE",
                        help="Create a separate translated subtitle track")
    parser.add_argument("--detect-language", action="store_true", help="Sample this file locally and report language guesses")
    parser.add_argument("--translate-existing", action="store_true", help="Translate the existing timed transcript only")
    parser.add_argument("--object-model", default=os.environ.get("YOLO_MODEL", "auto"))
    parser.add_argument("--object-stride", type=int, default=int(os.environ.get("YOLO_STRIDE", "3")))
    retry = parser.add_mutually_exclusive_group()
    retry.add_argument("--retry-transcript", action="store_true", help="Run speech recognition again for --file and preserve the previous transcript")
    retry.add_argument("--retry-empty-transcript", action="store_true", help="Retry speech recognition for a single file with an empty transcript")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--limit", type=int)
    parser.add_argument(
        "--retry-incomplete",
        action="store_true",
        help="Process only media currently marked failed, processing, or new",
    )
    parser.add_argument("--skip-transcription", action="store_true")
    parser.add_argument("--skip-sentiment", action="store_true")
    parser.add_argument("--skip-objects", action="store_true")
    parser.add_argument("--skip-motion", action="store_true")
    parser.add_argument("--skip-scenes", action="store_true")
    parser.add_argument("--diarize", action="store_true", default=os.environ.get("ENABLE_DIARIZATION", "0") == "1")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    start_worker(scheduled=os.getenv("OPHANIM_AV_SCHEDULED") == "1")
    if args.detect_language:
        if not args.file or not args.file.is_file():
            raise SystemExit("Language detection requires one existing --file")
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
        os.environ.setdefault("HF_HOME", str(args.derived / "cache" / "huggingface"))
        try:
            duration = duration_from_probe(ffprobe(args.file))
            print(json.dumps(detect_languages(args.file, args.whisper_model, duration)))
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
            raise SystemExit(str(error)) from error
        return 0
    if args.translate_existing and (not args.file or not args.subtitle_language or args.retry_transcript
                                    or args.retry_empty_transcript or args.analysis or args.task):
        raise SystemExit("--translate-existing requires --file and --subtitle-language without a retry or batch task")
    if args.language == "mixed" and args.subtitle_language not in (None, "en"):
        raise SystemExit("Mixed-language mode supports original speech and English subtitles.")
    if (args.language or args.subtitle_language) and not (args.file or args.dropped_files):
        raise SystemExit("Language options require --file or --dropped-files")
    if (args.retry_transcript or args.retry_empty_transcript) and (args.file is None or args.task is not None or args.analysis):
        raise SystemExit("A transcription retry requires --file with no other analysis task")
    if (args.task or args.analysis) and not (args.file or args.dropped_files):
        raise SystemExit("--task or --analysis requires explicit input paths")
    if args.dry_run and (args.task or args.analysis or args.dropped_files or args.retry_empty_transcript or args.retry_transcript):
        raise SystemExit("--dry-run previews missing-video cleanup")
    target = args.file.expanduser().absolute() if args.file is not None else None
    missing_video = (target is not None and target.suffix.lower() in VIDEO_EXTENSIONS and
                     not target.is_file() and not (args.task or args.analysis or args.retry_empty_transcript or args.retry_transcript))
    if args.dry_run or missing_video or (target is None and not args.dropped_files):
        try:
            reconcile(args.derived.expanduser().resolve(), only=target, dry=args.dry_run)
        except (sqlite3.Error, OSError, ValueError) as error:
            print(f"Video catalog cleanup failed: {error}", file=sys.stderr)
            return 1
        if args.dry_run or args.prune_missing or missing_video:
            return 0
    if args.file is None and not args.dropped_files and os.environ.get("OPHANIM_AV_ENABLE_ANALYSIS", "0") != "1":
        print("OphanimAV media analysis is disabled. Use the player to catalog files and folders.")
        return 0
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    source = args.source.expanduser().resolve()
    derived = args.derived.expanduser().resolve()
    if args.file is not None or args.dropped_files:
        if args.file is not None:
            target = args.file.expanduser().resolve()
            if not target.is_file() or target.suffix.lower() not in LIBRARY_EXTENSIONS:
                raise SystemExit(f"Expected one supported file: {target}")
            inputs = [target]
        else:
            raw = json.load(sys.stdin)
            if not isinstance(raw, list) or not all(isinstance(p, str) and p.strip() for p in raw):
                raise SystemExit("Expected a list of dropped file or folder paths")
            inputs = [Path(p).expanduser() for p in raw]
        if derived.exists() and not derived.is_dir():
            raise SystemExit(f"Library path is not a directory: {derived}")
        derived.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(derived, 0o700)
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["YOLO_OFFLINE"] = "true"
        os.environ["YOLO_AUTOINSTALL"] = "false"
        os.environ.setdefault("HF_HOME", str(derived / "cache" / "huggingface"))
        try:
            with contextlib.closing(init_db(derived / "catalog.sqlite3")) as conn:
                if args.dropped_files or args.task or args.analysis:
                    args.task = args.task or "catalog"
                    return process_drop(conn, inputs, derived, args)
                if target.suffix.lower() in IMAGE_EXTENSIONS:
                    raise ValueError("For a still image, choose --task objects")
                index_one(conn, target, derived, args.whisper_model, retry_empty=args.retry_empty_transcript,
                          retry=args.retry_transcript, language=args.language, subtitle_language=args.subtitle_language,
                          translate_existing=args.translate_existing)
        except Exception as error:
            logging.error("Single-file indexing failed: %s", error)
            return 1
        return 0
    if not source.is_dir():
        raise SystemExit(f"Source directory does not exist: {source}")
    derived.mkdir(parents=True, exist_ok=True)
    os.chmod(derived, 0o700)
    db_path = derived / "catalog.sqlite3"
    conn = init_db(db_path)
    json_dump(derived / "system-manifest.json", system_manifest())

    hf_token = None
    if args.diarize:
        try:
            from huggingface_hub import get_token

            hf_token = get_token()
        except ImportError:
            logging.warning(
                "Diarization enabled but huggingface_hub is unavailable; skipping diarization"
            )
        if not hf_token:
            logging.warning(
                "Diarization enabled but huggingface_hub found no credential; skipping diarization"
            )

    device, compute_type = gpu_device()
    logging.info("Compute device: %s; Whisper compute type: %s", device, compute_type)
    paths = discover(source)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_sources'").fetchone():
        imported = (Path(row[0]) for row in conn.execute("SELECT path FROM review_sources"))
        paths = sorted(set(paths).union(path for path in imported if path.suffix.lower() in MEDIA_EXTENSIONS and path.is_file()), key=lambda p: str(p).casefold())
    if args.retry_incomplete:
        retry_paths = {
            str(row[0])
            for row in conn.execute(
                "SELECT source_path FROM media WHERE status IN ('failed', 'processing', 'new')"
            ).fetchall()
        }
        paths = [path for path in paths if str(path) in retry_paths]
    if args.limit:
        paths = paths[:args.limit]
    logging.info("Discovered %d media files", len(paths))

    for path in paths:
        try:
            process_media(conn, path, derived, args, device, compute_type, hf_token)
        except KeyboardInterrupt:
            raise
        except Exception as error:
            logging.error("Failed %s: %s", path, error)
            logging.debug("%s", traceback.format_exc())
            with contextlib.suppress(Exception):
                conn.execute(
                    "UPDATE media SET status='failed', error=?, indexed_at=? WHERE source_path=?",
                    (f"{type(error).__name__}: {error}", now_iso(), str(path)),
                )
                conn.commit()
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
