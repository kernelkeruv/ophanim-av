# OphanimAV Reviewer


A local-first media review application built around Qt Multimedia, libVLC, Faster-Whisper, PySide6, OpenCV and Ultralytics. It indexes audio and video, creates timed transcripts, provides clickable word seeking, detects scenes, motion and objects, and preserves original media as read-only input.

<img width="1600" height="900" alt="image" src="https://github.com/user-attachments/assets/7ae0bb96-e5f6-4ec6-8c31-77114bea4508" />

## Reviewing recordings

Use **Inspect** to open a local file directly. **Media metadata** shows tracks, channel layouts, timing, recorded QuickTime tags and available Finder type/creator codes. **Image fingerprint** prints the file SHA-256 and a first-frame grayscale OpenCV perceptual hash for similarity searches. **Apple profile or MDM record** inventories recognized fields in local profiles, provisioning records, exported MDM plists and enrollment-token envelopes. It displays field presence and hashes without printing token or certificate contents. Signed-envelope reports distinguish extraction from signature verification.

```sh
ophanim-player --inspect-media "/path/to/recording.mov"
ophanim-player --inspect-image "/path/to/photo.png"
ophanim-player --inspect-profile "/path/to/export.mobileconfig"
ophanim-player --analyze-file "/path/to/recording.m4a"
```

Open `ophanim-player`. **Add files** and **Add folder** catalog locations and file dates locally. Adding a folder includes its subfolders. Select one row and choose **Play selected recording** to play the source. Existing transcripts and analysis events are available on their respective tabs.

Drag local files or folders from your file manager onto the player. Choose **Add to library** to catalog them immediately, or select **Transcribe speech**, **Detect objects**, and/or **Analyze video scene changes and camera-compensated motion**, then choose **Add and analyze**. Folder drops include subfolders. Speech applies to audio and video with audio tracks. Object detection applies to JPEG, PNG, WebP, BMP, TIFF and sampled video frames. Scene and motion analysis applies only to video. Processing uses local model files and only the dropped inputs. Open the **Transcript** or **Analysis events** tab for results. For photos, **Show annotated preview** displays the detected boxes. For video, an annotated proxy preserves timing and includes the original audio when available.

Each local analysis folder retains a source SHA-256, source size and modification time, the local model SHA-256 for object detection, the sampling or detector settings, and the generated derivative files. Automated object, scene, motion, and transcription results are review leads; they do not identify a speaker or person, establish what occurred, or establish the meaning of a recording.

Use **Case**, **Folder**, **From** and **To** together. Hover over a recording to see its full path and where its displayed date came from. Dates use a date in the filename, then a date in an enclosing folder, then local file modification time when available. Select one or more rows and choose **Organize selection** to add or remove a case or collection label, or enter a known recording date. HRTO and LTB shortcuts match those terms in labels and source paths. A named collection matches only its assigned recordings.

Choose **File → Index one recording…** to paste a path, or **File → Index selected recording** for the selected row. The equivalent command is `ophanim-index --file "/absolute/path/to/recording.mp3"`. This checks SHA-256, links an existing timed transcript when available, and otherwise transcribes speech locally on CPU using the cached model. The job can finish after the player closes. Open the result directly with `ophanim-player --select-file "/absolute/path/to/recording.mp3"`.

Use **Sort by** or click a column heading to order recordings. The arrow reverses the order. **Group by** puts recordings into sections by media type, format, file-size range, folder, date, or analysis status. Size sorting uses bytes. Hover over Size for the exact count.

Right-click a recording or press **Shift+F10** on its row. **Copy file** puts a file-manager item on the clipboard. **Copy path** copies text. **Open containing folder** opens the source directory. **File details** shows catalog information and reads the local media headers. **Retry transcript** runs speech recognition again on that file. When replacing an indexed transcript it keeps the previous files and speech records under the item's `transcript-history/` directory.

### Keyboard video review

Click the video and use **←** or **→** to pause and step to the previous or next frame. Press **Space** to resume. Choose **Settings → Left / Right arrows** or right-click the video to select **One frame**, **1 second**, **5 seconds**, **10 seconds** or **30 seconds**. The choice applies in both directions and is saved for the next launch. Timed jumps preserve playback or pause. The same controls work in full screen. In the library, text fields and menus the arrows keep their normal functions.

### Clickable timeline

Open a recording and click **Analyze timeline…**, or right-click a filename. Choose the local analyses to run. The same options are available when dropping files and folders. Speech transcription is optional. Existing detections appear automatically beneath the seek bar. The moving vertical line marks playback, and the gold flags above the bar are your own bookmarks.

| Band | What to review |
| --- | --- |
| Yellow | Camera-compensated motion |
| Green | A person detected in a sampled frame |
| Blue | Other detected objects |
| Purple | Scene change |
| Pink | Possible crying or sobbing |
| Orange | Loud sound or sudden rise in level |

Hover for the recorded time and available score or audio level. Click to seek to the start of a detection. Paused playback stays paused. Right-click to choose among nearby timestamps. The bands cover the entire recording, independently of filters or limits on **Analysis events**. A still photo has object detections in the event list and no playback timeline.

**Sound analysis** reads the first audio track locally. It uses a [YAMNet ONNX conversion](https://huggingface.co/mydubber-org/yamnet-onnx) and [Google's AudioSet class map](https://github.com/tensorflow/models/blob/master/research/audioset/yamnet/yamnet_class_map.csv) to flag possible crying when the model score reaches 0.35. Independently, 120 ms windows trigger loud-sound markers at −12 dBFS RMS, or a rise of at least 12 dB above the recent median reaching −24 dBFS. The settings, recording hash and results are stored in `sound-index.json`. Scores are model outputs. Check the original recording for missed or false detections before drawing conclusions. Person detections do not establish identity.

The installer fetches and verifies the local sound model. To install it separately, run `python sound_events.py --install-model` from the installed application directory using its virtual environment. To request timeline analysis for one video, run `ophanim-index --file "/path/to/recording.mp4" --analysis objects --analysis context --analysis sounds`. Omit stages you don't need.

### Themes

Open **Theme** and select **Dark**, **Light**, **Red** or **Blue**. For a personal palette, use **Choose custom colour…** to pick a swatch or enter a hex value such as `#E97520` in the HTML field. **Custom dark** and **Custom light** use the same saved colour. The player remembers the last theme and colour locally. Switching themes keeps the video position, edits and subtitle track. The yellow timeline markers and video captions keep their own colours.

### Languages and subtitles

Open a recording and click **Transcript → Transcribe / translate…**, or right-click a library filename. Whisper checks short speech samples locally. Select **Use German** or another suggested language, pick a language manually, or choose **Auto-detect** to check the recording again during transcription. **Mixed languages** rechecks the language in each Whisper window. Short switches within a window can be missed. Skip the sample check if you already know the language. Batch drops offer automatic detection per recording or a fixed language for the selection.

**Also translate to** creates a separate timed track. For example, choose German speech and English subtitles. To translate an existing timed transcript without replacing its wording or word times, select **Translate the saved transcript only** and specify its source language if needed. New source transcripts keep the previous version in `transcript-history/`. The **Analysis folder** contains `transcript.srt`, `transcript.vtt` and the translated files such as `translation.en.srt` and `translation.de.vtt`. Each translated track has a model and source record in its matching `.meta.json`. Review automated text, timing and translations against the recording.

Click **CC** or press **C** to show or hide captions at the current playback time. The adjacent menu selects the original, a translation, both together or an external SRT or WebVTT file. The player also finds matching subtitle files beside the recording. If the analysis SRT is missing, timed catalog text supplies the original captions. Audio recordings display caption text in the playback area. Captions are generated before playback and remain separate from the source video.

Drag the horizontal handle above **Transcript** and **Analysis events** to adjust their height. The player remembers the split. Double-click the handle to reset it. Press **F11**, double-click the video, or click **Full screen**. Move the pointer to reveal the controls during playback. **Space** pauses or resumes in fullscreen. **Esc** restores the previous layout.

The indexer also accepts these commands for individual recordings.

```sh
ophanim-index --file "/path/to/recording.mp4" --detect-language
ophanim-index --file "/path/to/recording.mp4" --language de --subtitle-language en
ophanim-index --file "/path/to/recording.mp4" --translate-existing --language en --subtitle-language de
```

The local models include [Whisper](https://github.com/openai/whisper) for transcription and fresh English speech translations, [M2M100](https://huggingface.co/facebook/m2m100_418M) for multilingual text translation, and [OPUS-MT English to German by Helsinki-NLP](https://huggingface.co/Helsinki-NLP/opus-mt-en-de) under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The installer verifies downloaded files and converts the two text translation models to CTranslate2 int8. To install them separately, run `python speech_languages.py --install-translation` in the installed app directory with its virtual environment active. Playback and speech sampling use local files.

### Tags, bookmarks and speaker review

Right-click a library filename or the name above playback and choose **Add tag / case / collection**. Choose a saved name or **New tag / case / collection…**. With a long list, **Find existing…** searches all names by any part of the label or case number. A check mark means all selected files already have that label. The **Case** filter shows matching recordings. Use **Organize selection…** to remove a label.

During video playback, press **Ctrl+B**, click **Bookmark**, or right-click the picture to capture the displayed frame time. Enter a name and optional notes. **Show in Analysis events** adds an entry to the **bookmark** filter. Click a yellow flag to pause there. Right-click it to edit or delete it. The arrow beside **Bookmark** lists all saved times, including flags that overlap at this zoom level. Auto-skip allows time around a bookmark.

### Confirm speakers

Open audio or video, then choose **Transcript → Confirm speakers…**. The first run groups speech locally and plays an example of the first estimated speaker. Use **Another example** if a voice is hard to hear. Enter a name and press **Enter** to hear the next group. Naming a group leaves its passages open for review.

Each active speaker gets a colour in the table, speaker menus and main transcript labels. **Same voice as → Merge…** combines duplicate groups and keeps the destination colour and name. When four speakers become three, the menus show Speakers 1 through 3. The remaining voices keep their colours even when their numbers change. Hover over the summary to see the original estimate.

The **#** column numbers passages in time order. Filters preserve those numbers. Use **Ctrl+G** to jump to a passage. **Uncertain only** includes short passages, overlaps, weak matches, isolated examples and unmatched speech cues. Listen and select a speaker, **New speaker…**, or **Unclear / no speech**. Choose **Confirm & next** or press **Ctrl+Enter**. To correct a decision, select the right speaker and confirm again. **Undo confirmation** marks the passage for review and removes it as a voice example. If the voice changes mid-passage, pause at the change and choose **Split here**. Splitting inserts a line and renumbers later passages.

#### Learning from confirmations

**Learn from confirmations** is on by default for each recording. The player prepares voice features in the background and caches them in the local catalog. It takes up to eight seconds from the longest isolated stretch of each passage and skips stretches shorter than 1.2 seconds. Only confirmed speaker assignments supply reference examples. Confirmations, corrections, merges and removals update the comparisons. The player compares voices without retraining Whisper or changing transcript words.

**Voice matches** shows possible matches for unconfirmed passages. **Different speaker suggested** narrows the list to disagreements with the current speaker. A strong match can preselect a speaker when you open a passage. Listen before confirming. Noise, overlapping voices and incorrect examples can produce wrong suggestions. The player leaves ambiguous matches blank and never confirms a match automatically.

Matching starts in **This recording only**. To use recurring speakers, choose **Voice set…** and type a set name. Choose the same set in each recording you want to link. Only named speakers with confirmed examples in that set supply references across recordings. Use a unique, consistent name per person. Identical names across the set are treated as one person. Keep unrelated matters in separate sets. Select **This recording only** to leave a set. Turning off learning leaves the set and clears this recording's cached voice features while keeping your decisions.

Bookmarks, speaker decisions and voice features stay in the local catalog for that path, file size and modification time. Altering or moving a file can separate it from its review. Original recordings, subtitle files and generated transcript rows remain intact.

The installer fetches checksum-pinned [sherpa-onnx models](https://k2-fsa.github.io/sherpa/onnx/speaker-diarization/models.html) for pyannote segmentation and WeSpeaker embeddings. To restore them, run `python speaker_diarization.py --install-models` in the installed app directory with the app's virtual environment active. Speaker review uses the first audio track, runs on CPU and requires no account. It is independent of the optional indexer diarization setting.

### Edit and export video

Hold **Ctrl** and scroll over the picture to zoom at the pointer from 1× to 8×. As you zoom in, the picture expands into the black space above and below it or on either side. Right-click the picture and choose **Fill playback pane** to zoom directly to the edges while keeping the original proportions. The pane clips the excess at the sides or top and bottom. Drag to pan. Click **Fit** beside the zoom level to see the whole frame again.

The recording's right-click menu and **Video edits** provide clockwise, counterclockwise and 180° rotation, horizontal and vertical flips, and brightness, contrast and gamma sliders. **Fit entire frame** clears the crop. **Reset all edits** restores the original view. Edits for each file are kept while the window stays open.

Choose **Save edited copy…** or **Ctrl+Shift+S** for a new H.264 MP4. The crop and color adjustments apply to the exported video. A zoomed export uses the visible portion of the picture at the time you start saving, at native resolution with up to one padding pixel per axis for encoding. FFmpeg copies compatible audio tracks and converts other audio to AAC. The default destination is an **Ophanim edits** folder beside the source. The export contains the selected video and its audio tracks. Review captions and interactive detection boxes are display overlays. If an annotated preview is open in the main edit menu, its baked-in annotations are part of the video being saved.

### Clean missing videos from the catalog

```sh
ophanim-index --prune-missing --dry-run
ophanim-index --prune-missing
```

The first command previews the paths. The second applies the cleanup. A normal `ophanim-index` run also reconciles missing videos. To check just one path, use `ophanim-index --file "/absolute/path/to/missing.mov" --dry-run`, then omit `--dry-run` to apply. Cleanup defers unavailable storage and ambiguous copies. It promotes a surviving copy after checking its SHA-256, retaining the media ID and transcript. Before a removal it snapshots affected index records under `prune-history/` in the library. Source recordings and existing analysis directories are retained.

Automatic media analysis is disabled by default. The optional command-line analysis pass requires `OPHANIM_AV_ENABLE_ANALYSIS=1` in the local configuration and an explicit start. The review library works independently of this pass.

## Privacy boundary

This repository contains source code and deployment templates only. It intentionally excludes original media, captions, transcripts, SQLite catalogs, analysis output, thumbnails, model weights, caches, logs, access tokens and machine-specific configuration.

## Repository layout

- `src/ophanim_av.py`; indexing, transcription and analysis pipeline.
- `src/player.py`; PySide6 and libVLC review interface.
- `scripts/install-ophanim-av.sh`; Fedora-oriented installer snapshot, when available.
- `scripts/regenerate-icons.py`; rebuilds all distributed icon variants from one canonical source icon.
- `scripts/packaging/`; CI packaging scripts for Windows, Linux and macOS installers.
- `scripts/launchers/`; user command wrappers.
- `scripts/upgrades/`; migration and repair scripts.
- `systemd/`; user service and timer templates.
- `config/config.env.example`; generic configuration example.
- `scripts/privacy-check.sh`; pre-push repository privacy guard.

## Configuration

Copy `config/config.env.example` into your local configuration directory and replace the placeholder paths. Never commit the real configuration, Hugging Face token, media, derived output or SQLite catalog.

## Canonical icon source

`assets/ophanimav.png` is the canonical application icon. Regenerate all shipped icon variants from it with:

`python3 scripts/regenerate-icons.py`

## Status

This is an exported snapshot of a working local installation. Review dependency licensing and installation assumptions before publishing the repository publicly or distributing binaries.

## Build artifacts in CI

Installer generation is handled by `.github/workflows/package-artifacts.yml` with isolated platform jobs:

- Windows EXE and MSI artifacts.
- Linux DEB, RPM and Arch artifacts.
- macOS Intel and Apple Silicon DMG artifacts.

Each platform uploads artifacts independently so one platform failure does not stop other platform outputs.

## AV performance telemetry

Each indexed media item now writes `/performance-metrics.json` in its work directory with stage timing metrics (audio extraction, transcription, sentiment, scene/motion/object passes, and event persistence). Use these metrics as the baseline when tuning pipeline throughput.

## Optional Hugging Face integration

OphanimAV remains fully functional without a Hugging Face account. Authentication is optional and is delegated to `huggingface_hub`; OphanimAV does not maintain its own token file. `ophanim-models status` performs a local credential-presence check only. `whoami` and `search` are the explicit network operations.

```bash
ophanim-models status
ophanim-models login
ophanim-models logout
ophanim-models whoami
ophanim-models current
ophanim-models search whisper
```

Local-first privacy remains the default. This integration contains no media or analysis upload call and does not upload source media, transcripts, frames, SQLite catalogs, thumbnails, embeddings, or derived analysis data. Model downloads and an explicitly requested Hub search still use the network.


## Hardware-aware YOLO26 vision

OphanimAV defaults to `YOLO_MODEL=auto`. `ophanim-yolo select` inspects currently free CUDA VRAM, Apple MPS, system RAM and CPU capacity; it reserves 2.5 GiB of CUDA VRAM for desktop playback and other work, then smoke-tests a suitable YOLO26 model and falls back automatically.

```bash
ophanim-yolo profile
ophanim-yolo select --force --policy accuracy
ophanim-yolo status
```

## Review UI and generated files

The player groups indexed content into **Transcript**, **Analysis events** and **Files** tabs. Filter the library by processing status or search for event labels, bookmark notes and tracks. The event list limits machine-generated results per view to keep long recordings responsive. The Files tab shows the exact local paths for SRT/VTT captions, translations, transcript exports, YOLO object events, motion intervals, manifests and performance metrics.

**Open in VLC** launches the current source or finished AI preview. With CC enabled, it passes the selected subtitle file when one exists. For bilingual playback VLC receives the translation. Background indexing can finish while the player remains open. To load a finished preview, click **Load finished AI preview** in **Files**, or enable both **Show annotated preview** and **Switch when preview finishes**.

For local throughput, start with `YOLO_STRIDE=10`, leave word-level transcript links off for very long recordings, and use the generated `performance-metrics.json` to identify whether Whisper, motion analysis or YOLO is the actual bottleneck before changing model size or image resolution.
