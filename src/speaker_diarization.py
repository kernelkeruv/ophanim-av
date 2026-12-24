"""Isolated local speaker analysis. Only --install-models uses the network."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
from pathlib import Path

MODELS = Path.home() / ".local/share/ophanim-av/models/speakers"
SEGMENTATION = "sherpa-onnx-pyannote-segmentation-3-0"
EMBEDDING = "wespeaker_en_voxceleb_resnet34_LM.onnx"
SEGMENT_SHA = "220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079"
ARCHIVE_SHA = "24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488"
EMBED_SHA = "ce2c5db3fb2c438f1d58de35577c951bc27ea0d41ef74968de4a480a1a59e39b"
THRESHOLD = 0.80


def verify_models():
    for name, digest in [(SEGMENTATION + ".onnx", SEGMENT_SHA), (EMBEDDING, EMBED_SHA)]:
        path = MODELS / name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("Missing or changed speaker model. Run speaker_diarization.py --install-models.")


def install_models():
    import io
    import tarfile
    from tempfile import TemporaryDirectory
    from urllib.request import urlopen

    def download(name, digest):
        url = "https://github.com/k2-fsa/sherpa-onnx/releases/download/" + name
        with urlopen(url, timeout=90) as response:
            data = response.read(40_000_000)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Unexpected model checksum for " + name)
        return data

    MODELS.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        verify_models()
        return
    except ValueError:
        pass
    with TemporaryDirectory(dir=MODELS) as temp:
        root = Path(temp)
        archive = download(f"speaker-segmentation-models/{SEGMENTATION}.tar.bz2", ARCHIVE_SHA)
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:bz2") as package:
            for src, dest in [("model.onnx", SEGMENTATION + ".onnx"), ("LICENSE", SEGMENTATION + ".LICENSE")]:
                (root / dest).write_bytes(package.extractfile(f"{SEGMENTATION}/{src}").read())
        # The release tag uses this spelling upstream.
        (root / EMBEDDING).write_bytes(download("speaker-recongition-models/" + EMBEDDING, EMBED_SHA))
        for path in root.iterdir():
            path.chmod(0o600)
            path.replace(MODELS / path.name)
    verify_models()


def analyze(path, progress):
    import numpy as np
    import sherpa_onnx as sherpa

    verify_models()
    config = sherpa.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(MODELS / (SEGMENTATION + ".onnx"))), num_threads=3),
        embedding=sherpa.SpeakerEmbeddingExtractorConfig(model=str(MODELS / EMBEDDING), num_threads=3),
        clustering=sherpa.FastClusteringConfig(threshold=THRESHOLD, compute_confidence=True),
        min_duration_off=0.25, min_duration_on=0.2)
    if not config.validate():
        raise ValueError("Invalid speaker analysis settings.")
    engine = sherpa.OfflineSpeakerDiarization(config)
    # A single pass keeps the same cluster IDs across the whole recording.
    # Decode in memory so previews and cancelled jobs leave no audio files behind.
    command = ["ffmpeg", "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file,pipe",
               "-i", str(path), "-map", "0:a:0", "-vn", "-ar", str(engine.sample_rate),
               "-ac", "1", "-f", "f32le", "pipe:1"]
    decoded = subprocess.run(command, capture_output=True, check=False)
    if decoded.returncode or not decoded.stdout:
        raise ValueError("Cannot decode the audio track. Check that this recording has playable audio.")
    samples = np.frombuffer(decoded.stdout, dtype=np.float32)
    turns = []
    if len(samples) >= engine.sample_rate // 5 and np.any(samples):
        for span in engine.process(samples, callback=progress).sort_by_start_time():
            start = max(0, round(span.start * 1000))
            end = min(len(samples) * 1000 // engine.sample_rate, round(span.end * 1000))
            if end > start:
                score = round(span.confidence, 4) if math.isfinite(span.confidence) else 0
                turns.append([start, end, span.speaker, score])
    model = f"{SEGMENTATION} + {EMBEDDING} (sherpa-onnx {sherpa.__version__}, {THRESHOLD})"
    return {"model": model, "turns": turns}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    task = parser.add_mutually_exclusive_group(required=True)
    task.add_argument("--install-models", action="store_true")
    task.add_argument("--recording", type=Path)
    args = parser.parse_args()
    if args.install_models:
        install_models()
        return

    def progress(done, total):
        print(f"progress {done} {total}", file=sys.stderr, flush=True)
        return 0

    try:
        result = analyze(args.recording, progress)
    except (ValueError, OSError, ImportError, RuntimeError) as error:
        sys.exit(f"Speaker analysis failed. {error}")
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
