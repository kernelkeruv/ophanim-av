"""Whisper language choices and offline subtitle translation for OphanimAV."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

from index_control import worker_threads

# Whisper uses jw for Javanese. The translation model uses jv.
WHISPER_CODES = """
af am ar as az ba be bg bn bo br bs ca cs cy da de el en es et eu fa fi fo fr gl gu ha haw he hi hr ht
hu hy id is it ja jw ka kk km kn ko la lb ln lo lt lv mg mi mk ml mn mr ms mt my ne nl nn no oc pa pl
ps pt ro ru sa sd si sk sl sn so sq sr su sv sw ta te tg th tk tl tr tt uk ur uz vi yi yo zh yue
""".split()
TRANSLATION_CODES = """
af am ar ast az ba be bg bn br bs ca ceb cs cy da de el en es et fa ff fi fr fy ga gd gl gu ha he hi
hr ht hu hy id ig ilo is it ja jv ka kk km kn ko lb lg ln lo lt lv mg mk ml mn mr ms my ne nl no ns oc
or pa pl ps pt ro ru sd si sk sl so sq sr ss su sv sw ta th tl tn tr uk ur uz vi wo xh yi yo zh zu
""".split()
MODES = ("auto", "mixed", *WHISPER_CODES)
MT_DIR = Path.home() / ".local/share/ophanim-av/models/m2m100-418M-int8"
MODEL = "facebook/m2m100_418M"
REVISION = "55c2e61bbf05dfb8d7abccdc3fae6fc8512fd636"
TOKENIZER = "sentencepiece.bpe.model"
GERMAN_DIR = MT_DIR.parent / "opus-mt-en-de-int8"
GERMAN_MODEL = "Helsinki-NLP/opus-mt-en-de"
GERMAN_REVISION = "6183067f769a302e3861815543b9f312c71b0ca4"


def mt_code(code):
    return {"jw": "jv", "nn": "no"}.get(code, code)


def mt_ready(directory=MT_DIR):
    tokenizers = ("source.spm", "target.spm") if directory == GERMAN_DIR else (TOKENIZER,)
    return all((directory / name).is_file()
               for name in ("model.bin", "config.json", "shared_vocabulary.json", *tokenizers))


def translation_model(source, target):
    if source == "en" and target == "de" and mt_ready(GERMAN_DIR):
        return GERMAN_DIR, f"{GERMAN_MODEL}@{GERMAN_REVISION}"
    return MT_DIR, f"{MODEL}@{REVISION}"


def language_metadata(directory):
    if directory:
        try:
            data = json.loads((directory / "transcription-metadata.json").read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {}


def cue_digest(cues):
    """Fingerprint catalog-only transcripts for checking derived translations."""
    digest = hashlib.sha256()
    for cue in cues:
        row = [round(cue["start"] * 1000), round(cue["end"] * 1000), cue["text"]]
        digest.update(json.dumps(row, ensure_ascii=False).encode("utf-8"))
    return digest.hexdigest()


def detect_languages(source, model_name, duration):
    """Sample speech near the beginning, middle and end without touching the index."""
    import numpy as np
    from faster_whisper import WhisperModel
    from faster_whisper.vad import get_speech_timestamps

    offsets = [0]
    if duration > 45:
        offsets.append(max(24, duration / 2 - 12))
    if duration > 85:
        offsets.append(duration - 25)
    samples = []
    for offset in offsets:
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", str(offset), "-i", str(source),
             "-t", "24", "-map", "0:a:0", "-vn", "-ar", "16000", "-ac", "1", "-f", "f32le", "pipe:1"],
            capture_output=True, check=False)
        if result.returncode:
            if not offset:
                raise ValueError("Could not read an audio track.")
            continue
        audio = np.frombuffer(result.stdout, dtype="<f4")
        if len(audio) < 8000 or not np.any(audio):
            continue
        spans = get_speech_timestamps(audio)
        if spans:
            voiced = np.concatenate([audio[span["start"]:span["end"]] for span in spans])
            if len(voiced) >= 8000:
                samples.append((offset, voiced))
    if not samples:
        return []
    model = WhisperModel(model_name, compute_type="int8", device="cpu", num_workers=1,
                         cpu_threads=worker_threads(), local_files_only=True)
    if not model.model.is_multilingual:
        raise ValueError("Select a multilingual Whisper model to detect other languages.")
    votes = {}
    for offset, sample in samples:
        code, prob, _ = model.detect_language(audio=sample)
        entry = votes.setdefault(code, {"code": code, "score": 0, "hits": 0, "offset": round(offset, 2)})
        entry["score"] = max(entry["score"], float(prob))
        entry["hits"] += 1
    return sorted(votes.values(), key=lambda item: item["hits"] * item["score"], reverse=True)


def translate_segments(segments, source, target):
    """Translate the saved wording, retaining each cue's source times."""
    import ctranslate2
    import sentencepiece

    source = mt_code(source)
    if source not in TRANSLATION_CODES or target not in TRANSLATION_CODES:
        raise ValueError("This language pair is unavailable for local text translation. "
                         "Use a fresh Whisper transcription for English subtitles.")
    if source == target:
        raise ValueError("The requested subtitles already match the source language.")
    directory, _ = translation_model(source, target)
    if not mt_ready(directory):
        raise ValueError("Local translation model missing. Run speech_languages.py --install-translation.")
    german = directory == GERMAN_DIR
    tokenizer = sentencepiece.SentencePieceProcessor(model_file=str(directory / ("source.spm" if german else TOKENIZER)))
    decoder = sentencepiece.SentencePieceProcessor(model_file=str(directory / "target.spm")) if german else tokenizer
    translator = ctranslate2.Translator(str(directory), device="cpu", compute_type="int8",
                                       intra_threads=worker_threads(6))
    translated = []
    tags = [] if german else [f"__{source}__"]
    prefix = [] if german else [f"__{target}__"]
    for start in range(0, len(segments), 12):
        batch = segments[start:start + 12]
        inputs = [[*tags, *tokenizer.encode(s["text"], out_type=str), "</s>"] for s in batch]
        if any(len(tokens) > (500 if german else 1000) for tokens in inputs):
            raise ValueError("A caption exceeds the translation model's input length. Split the cue first.")
        outputs = translator.translate_batch(inputs, target_prefix=[prefix for _ in inputs],
                                             max_input_length=1024, max_decoding_length=512, beam_size=5)
        for cue, output in zip(batch, outputs, strict=True):
            tokens = output.hypotheses[0]
            text = decoder.decode(tokens[len(prefix):]).strip()
            if not text or tokens[:len(prefix)] != prefix:
                raise ValueError("The local model could not translate a caption.")
            translated.append({"start": cue["start"], "end": cue["end"], "text": text})
    return translated


def install_translation():
    """Provision from pinned upstream revisions. Playback never downloads models."""
    _install_model(MT_DIR, MODEL, REVISION, (TOKENIZER,), {
        "config.json": "df0ae43e4e4b0d7e3c97b7f447857a70ef6b6a2aa1f145cedbcc730d95f67134",
        "generation_config.json": "aed76366507333ddbb8bd49960f23c82fe6446b3319a46a54befdb45324ccf61",
        "pytorch_model.bin": "d907ea45e4e4b9db163382a6674f6218b3c59566fe06d77f4055c208b4e87ed1",
        TOKENIZER: "d8f7c76ed2a5e0822be39f0a4f95a55eb19c78f4593ce609e2edbc2aea4d380a",
        "special_tokens_map.json": "c1a4f86c3874d279ae1b2a05162858db5dd6c61665d84223ed886cbcff08fda6",
        "tokenizer_config.json": "a53e6aa83da0b82565ed90c3849056307a9453843322ac5b8439ec4b9497fe48",
        "vocab.json": "b6e77e474aeea8f441363aca7614317c06381f3eacfe10fb9856d5081d1074cc",
    })
    _install_model(GERMAN_DIR, GERMAN_MODEL, GERMAN_REVISION, ("source.spm", "target.spm"), {
        "config.json": "41c7890e6f6c1f72c5c626569cfe739a8362080940edbb1747f25173f541653b",
        "generation_config.json": "e5cccf365761fb31175fc978a75f5e857a822f173d0e447aa3a25d7cbcda15a4",
        "pytorch_model.bin": "da068344b1b0c20e6d4a8f77f48e06646b90d679029006b18579e68977206bdd",
        "source.spm": "678f2a1177d8389f67b66299762dcc4fc567e89b07e212ba91b0c56daecf47ce",
        "target.spm": "bbd1f495eea99c8e21ae086d9146e0fa7b096c3dfdd9ba07ab8b631889df5c9b",
        "tokenizer_config.json": "052c28be2c51ea3398bf9b9de92004270e29a51f8404f9921ec025986ffbefae",
        "vocab.json": "0d70d89fee4a8b4ef99a56d712163baadcabd5600a597f71515547ee70306329",
    })


def _install_model(destination, model, revision, tokenizers, hashes):
    import shutil
    import tempfile
    from urllib.request import urlopen

    if mt_ready(destination):
        return
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
        source = Path(scratch) / "original"
        source.mkdir()
        for name, digest in hashes.items():
            url = f"https://huggingface.co/{model}/resolve/{revision}/{name}"
            with urlopen(url, timeout=120) as response, (source / name).open("wb") as out:
                shutil.copyfileobj(response, out)
            with (source / name).open("rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
                    raise ValueError("Translation model checksum mismatch for " + name)
        os.environ["HF_HUB_OFFLINE"] = "1"
        from ctranslate2.converters import TransformersConverter

        output = Path(scratch) / "converted"
        TransformersConverter(str(source)).convert(str(output), quantization="int8")
        for filename in tokenizers:
            shutil.copyfile(source / filename, output / filename)
        output.chmod(0o700)
        output.rename(destination)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--install-translation", action="store_true", required=True)
    parser.parse_args()
    install_translation()
