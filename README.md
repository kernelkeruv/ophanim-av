# OphanimAV Reviewer

OphanimAV helps you find a moment in a long recording and check it against the original. Search a transcript, jump to a spoken word, or go straight to the frame where the camera detected movement. The desktop player reads the source media and keeps captions, analysis and annotated previews in a separate local library.

<img width="1920" height="1080" alt="image" src="https://github.com/user-attachments/assets/01505501-954d-4a64-a8b4-989f5d2b4b82" />

[New review tools](#new-review-tools) · [Quick start](#quick-start) · [Review a recording](#review-a-recording) · [Generated files](#generated-files) · [Privacy](#privacy) · [Development](#development)

## New review tools

The [multilingual review branch](https://github.com/kernelkeruv/ophanim-av/tree/feature/multilingual-review-themes) contains the updated player. Choose that branch for the controls below. The [quick start](#quick-start) on this page covers `main`.

| What you want to do | Where to start in the updated player |
| --- | --- |
| Check who spoke | [Confirm speakers](https://github.com/kernelkeruv/ophanim-av/blob/feature/multilingual-review-themes/README.md#confirm-speakers) gives each voice a colour and each passage a number. Listen to examples, name speakers, merge duplicates and correct individual passages. |
| Find a recurring voice | [Learn from confirmations](https://github.com/kernelkeruv/ophanim-av/blob/feature/multilingual-review-themes/README.md#learning-from-confirmations) uses reviewed speech to suggest matches. A local voice set can link recordings you choose. |
| Follow another language | Use [Languages and subtitles](https://github.com/kernelkeruv/ophanim-av/blob/feature/multilingual-review-themes/README.md#languages-and-subtitles) for language detection, manual selection, translations and bilingual playback. |
| Inspect a frame | [Playback controls](https://github.com/kernelkeruv/ophanim-av/blob/feature/multilingual-review-themes/README.md#playback-controls) let you step one frame at a time, set timed jumps, zoom at the pointer, fill the pane and bookmark a frame. |
| Locate activity | The [colour-coded timeline](https://github.com/kernelkeruv/ophanim-av/blob/feature/multilingual-review-themes/README.md#clickable-timeline) marks motion, people, objects, scene changes, loud sounds and possible crying. Click a mark to seek. |
| Organize a review | [Tags and collections](https://github.com/kernelkeruv/ophanim-av/blob/feature/multilingual-review-themes/README.md#recording-library) group files by case or project. Change the theme and resize the transcript panel to suit your screen. |

## Quick start

For an existing installation, open `ophanim-player` and select an indexed recording. If you want the updated player, use its [Fedora setup guide](https://github.com/kernelkeruv/ophanim-av/blob/feature/multilingual-review-themes/README.md#fedora-setup).

### Run from source on Linux

Start in the repository root on `main` with Python 3.13, FFmpeg, ffprobe and VLC with libVLC installed. Create a virtual environment for the [Python dependencies](requirements.in).

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.in
```

Use a small folder containing a test recording with speech. Keep the source and output directories separate. Replace the example paths below, then run the commands in the same shell to index one file and open the player.

```bash
export OPHANIM_AV_SOURCE="$HOME/Videos/ophanim-sample"
export OPHANIM_AV_DERIVED="$HOME/.local/share/ophanim-av/sample-library"
python src/ophanim_av.py --limit 1
python src/player.py
```

The indexer creates `catalog.sqlite3` before the player opens. The first run may download model weights. For a silent video, add `--skip-transcription`. To try scene and motion analysis without running the object detector, add `--skip-objects`. Omit `--limit 1` when you are ready to process the full source folder, including subfolders.

The [Fedora installer on main](scripts/install-ophanim-av.sh) contains an earlier bundled player and enables a recurring indexing timer. The source commands above use the checked-out code and leave scheduling under your control.

## Review a recording

1. **Find the file.** Filter the library by filename, folder or processing status. Double-click an indexed row to play it. Press **Space** to pause or resume.
2. **Find a passage.** In **Transcript**, press **Ctrl+F**, enter a phrase and choose **Find**. Click a timestamp to seek. Turn on **Word-level links** for individual words when word timings are available.
3. **Check activity.** In **Events**, filter by object, motion, speech or scene. Search labels, track IDs or metadata and click a result to play from its start. Refine the filter if the view reaches its result limit.
4. **Compare the preview with the source.** Use **Show AI boxes and motion** to view annotations. If indexing finishes during playback, choose **Load finished AI preview** or enable **Switch when preview finishes**. Turn off the annotated view to check the original.
5. **Open the output.** In **Files**, double-click a ready file or choose **Copy SRT path**. **Open in VLC** opens the current source or preview with the SRT track when available.

With the user indexing service installed, **Add files** and **Add folder** check SHA-256 hashes for duplicates and queue new recordings. **Index now** requests an indexing pass. For a source-only setup, put recordings in the source folder and run `python src/ophanim_av.py` again.

## Generated files

Open **Files** for exact local paths. The indexer places each recording's results under `OPHANIM_AV_DERIVED/items/`. Available files depend on the media and analysis stages.

| Output | What it contains |
| --- | --- |
| `transcript.srt`, `transcript.vtt` | Timed captions for a media player |
| `transcript.txt`, `transcript.json` | Readable transcript and structured speech segments |
| `annotated-preview.mp4` | A separate video with detection overlays |
| `object-events.json`, `motion-intervals.json`, `scenes.json` | Detected objects, movement and scene changes |
| `review-intervals.json` | Time ranges used by **Auto-skip inactive** |
| `source.sha256`, `manifest.json` | Source digest, media metadata and processing settings |
| `performance-metrics.json` | Time spent on each processing stage |

### Models and performance

Faster-Whisper transcribes speech. OpenCV, PySceneDetect and Ultralytics handle visual analysis. The [configuration example](config/config.env.example) lists the model settings. With `YOLO_MODEL=auto`, the indexer checks hardware capacity and tests candidate YOLO26 models. The default CUDA memory reserve is 2.5 GiB. Increase `YOLO_STRIDE` to sample fewer frames, at the cost of missing some brief events.

```bash
python src/yolo_auto.py profile
python src/yolo_auto.py select --force --policy accuracy
python src/yolo_auto.py status
```

For long transcripts, leave word links off until needed. Check `performance-metrics.json` before changing model size or frame sampling.

## Privacy

OphanimAV processes recordings locally. Model downloads, sign-in, remote account checks and model searches can use the network. Optional pyannote speaker diarization uses Hugging Face credentials. The installed `ophanim-models status` command checks for local credentials. Use `ophanim-models login` for interactive sign-in and `ophanim-models whoami` for a remote check.

Keep recordings, captions, analysis folders, local configuration, databases and credentials out of Git. See [Security and privacy](SECURITY.md). Verify automated transcripts, speaker estimates and detections against the original recording before relying on them.

## Development

| Location | Purpose |
| --- | --- |
| [src/player.py](src/player.py) | PySide6 and libVLC review player |
| [src/ophanim_av.py](src/ophanim_av.py) | Catalog, speech recognition and video analysis |
| [scripts/launchers](scripts/launchers) and [systemd](systemd) | User commands and service templates |
| [scripts/packaging](scripts/packaging) | Platform build scripts |
| [assets/ophanimav.png](assets/ophanimav.png) | Source icon for `python3 scripts/regenerate-icons.py` |

Run `bash scripts/privacy-check.sh` before committing or pushing. The [installer workflow](.github/workflows/package-artifacts.yml) runs manually or on `v*` tags. Separate jobs target Windows EXE/MSI, Linux DEB/RPM/Arch and macOS Intel/Apple Silicon DMGs. Review platform requirements and dependency licences before distributing builds.
