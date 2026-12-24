"""Local sound review leads. Only --install-model connects to a model host."""
from __future__ import annotations

import hashlib
import subprocess
from collections import deque
from functools import lru_cache
from pathlib import Path
from statistics import median

MODEL = Path.home() / ".local/share/ophanim-av/models/sounds/yamnet.onnx"
REVISION = "fc1697c7001385c7aead5a7411cf0474a4812a5d"
MODEL_SHA = "844ee869ca5426d12c6aa1876280c40099487bda74827da1ccbeeaffbe7143dd"
LICENSE_SHA = "4f10acc209addacfad28293315c74c4cd648f771ee1263a748f1781d1e0265e4"
RATE = 16000
HOP = 7680
WINDOW = 15600
LEVEL_STEP = HOP // 4
CRY_THRESHOLD = .35
LOUD_DB = -12
RISE_DB = 12
FLOOR_DB = -24


def valid(path, sha):
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha


def install():
    from tempfile import TemporaryDirectory
    from urllib.request import urlopen

    base = f"https://huggingface.co/mydubber-org/yamnet-onnx/resolve/{REVISION}/"
    MODEL.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=MODEL.parent) as tmp:
        for filename, path, sha in (("LICENSE", MODEL.with_suffix(".LICENSE"), LICENSE_SHA),
                                     ("yamnet.onnx", MODEL, MODEL_SHA)):
            if valid(path, sha):
                continue
            stage = Path(tmp) / filename
            with urlopen(base + filename, timeout=90) as response:
                stage.write_bytes(response.read(18_000_000))
            if not valid(stage, sha):
                raise ValueError("Unexpected YAMNet checksum for " + filename)
            stage.chmod(0o600)
            stage.replace(path)


@lru_cache(maxsize=1)
def classifier():
    import onnxruntime as ort

    if not valid(MODEL, MODEL_SHA):
        raise ValueError("Missing or changed YAMNet model. Run sound_events.py --install-model.")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    return ort.InferenceSession(str(MODEL), options, providers=["CPUExecutionProvider"])


def _record(events, kind, label, start, end, value, metadata):
    """Combine consecutive windows of one kind, keeping the strongest observation."""
    if events and start <= events[-1]["end"] + .001:
        entry = events[-1]
        entry["end"] = end
        if entry["metadata"]["peak"] >= value:
            return
    else:
        entry = dict(kind=kind, label=label, start=start, end=end)
        events.append(entry)
    entry["confidence"] = value if kind == "cry" else None
    entry["metadata"] = dict(metadata, peak=value, peak_time=start)


def analyze_stream(stream, session):
    """Read mono float32 PCM in bounded blocks. Preserve YAMNet's overlapping windows."""
    import numpy as np

    loud, cries = [], []
    recent = deque(maxlen=42)
    offset, carry = 0, b""
    step = 32 * HOP
    block = step + WINDOW - HOP
    while True:
        data = carry + stream.read(block * 4 - len(carry))
        audio = np.frombuffer(data, dtype="<f4")
        if not audio.size:
            break
        final = audio.size < block
        used = audio.size if final else step
        for i in range(0, used, LEVEL_STEP):
            samples = audio[i:i + LEVEL_STEP]
            db = round(10 * float(np.log10(max(float(np.mean(samples ** 2)), 1e-12))), 2)
            baseline = median(recent) if len(recent) >= 8 else None
            if db >= LOUD_DB or (baseline is not None and db >= FLOOR_DB and db >= baseline + RISE_DB):
                _record(loud, "loud", "Loud sound", (offset + i) / RATE, (offset + i + len(samples)) / RATE,
                        db, {"rms_dbfs": db, "baseline_dbfs": baseline})
            recent.append(db)
        scores = session.run(["output_0"], {"waveform": audio})[0]
        # Google AudioSet / YAMNet indices 19 and 20 are crying/sobbing and infant crying.
        for i, row in enumerate(scores):
            first = i * HOP
            if first >= used:
                break
            score = round(float(max(row[19], row[20])), 5)
            if score >= CRY_THRESHOLD:
                _record(cries, "cry", "Possible crying", (offset + first) / RATE,
                        (offset + min(audio.size, first + WINDOW)) / RATE, score,
                        {"class_index": 19 if row[19] >= row[20] else 20, "model": "YAMNet"})
        if final:
            break
        offset += step
        carry = data[step * 4:]
    return sorted(loud + cries, key=lambda event: event["start"])


def detect(source):
    session = classifier()
    command = [
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-map", "0:a:0", "-vn",
        "-af", "aresample=16000:async=1:first_pts=0", "-ac", "1", "-ar", str(RATE), "-f", "f32le", "pipe:1",
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        try:
            events = analyze_stream(process.stdout, session)
        finally:
            process.stdout.close()
        if process.wait():
            raise ValueError("Could not decode the audio for sound detection.")
    settings = {
        "model": "mydubber-org/yamnet-onnx@" + REVISION, "model_sha256": MODEL_SHA,
        "cry_threshold": CRY_THRESHOLD, "sample_rate": RATE, "audio_stream": 0,
        "rms_window_seconds": LEVEL_STEP / RATE, "absolute_dbfs": LOUD_DB,
        "rise_db": RISE_DB, "relative_floor_dbfs": FLOOR_DB, "baseline_windows": 42,
    }
    return events, settings


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Install and verify the local sound event model")
    parser.add_argument("--install-model", required=True, action="store_true")
    parser.parse_args()
    install()
