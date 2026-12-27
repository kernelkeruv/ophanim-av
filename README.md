# OphanimAV Reviewer

**[Ophanim AV Cloud Lab](lab/README.md)** brings case review to a web browser. Run analysis on a private server, bring media in directly from connected storage, and pair the desktop player to upload originals or process selected jobs. See [model APIs and compute workers](lab/PROVIDERS.md), [storage accounts](lab/STORAGE.md), [Google Photos Picker](lab/GOOGLE_PHOTOS.md) and [private HTTPS hosting](lab/DEPLOY.md).

OphanimAV is a desktop player for reviewing recordings on your own computer. Find a spoken phrase, compare a translation, check who spoke, or step through video one frame at a time. Mark the moments you want to revisit. Captions, review decisions and analysis stay separate from the source media.

<img width="1600" height="900" alt="image" src="https://github.com/user-attachments/assets/7ae0bb96-e5f6-4ec6-8c31-77114bea4508" />

[Quick start](#quick-start) · [Cloud import](#import-cloud-media) · [Review map](#review-map) · [Playback](#playback-controls) · [Subtitles](#languages-and-subtitles) · [Speakers](#confirm-speakers) · [Timeline](#clickable-timeline) · [Export](#edit-and-export-video) · [Fedora setup](#fedora-setup) · [Privacy](#privacy-and-storage)

## Quick start

These instructions cover the player in this checkout. If you are setting up the player for the first time, start with [Fedora setup](#fedora-setup).

1. In Dolphin choose **Open With → OphanimAV** for one or more local media files. You can also start `ophanim-player` and press **Ctrl+O** or drop files onto the playback area. Files opened directly from Dolphin start in **Player view**. Click **Show suite** or press **F9** to reveal the library and analysis panels.
2. To keep a recording in the library, choose **File → Add playing file to library** or drop files onto the library pane. To play a library recording, double-click its row. For photos, choose **View selected image**.
3. Open **Transcript → Transcribe / translate…** for speech, or **Analyze timeline…** for movement, people, objects, scene changes and sound. You can run the stages separately.
4. Click a timestamp to return to the source. Press **Ctrl+B** on a video frame to save a bookmark. Open **Files** to find captions, previews and analysis results.
5. Open **Review map…** with **Ctrl+Shift+M**. Choose a case, add topics under **My focus…** and try a **Quick round**.

### Try the source build on Linux

With Python 3.13, FFmpeg, ffprobe and VLC with libVLC installed, run these commands from the extracted source folder. This example uses a separate local library. The installed `ophanim-index` launcher takes priority if present, so use a matching version of the player and indexer.

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.in
export OPHANIM_AV_DERIVED="$HOME/.local/share/ophanim-av/cloud-review"
python src/player.py
```

You can import, view and run video scene and motion analysis without downloading model weights. See [Prepare local models](#prepare-local-models) for the other analysis stages.

## Import cloud media

Choose **Cloud import…** in the recording library, or drop a downloaded ZIP into the player. OphanimAV copies your selection into the local library so you can disconnect the source and keep reviewing. Use **Add files…** or **Add folder…** instead if you already have permanent local copies and want to use them in place.

| Source | What to choose |
| --- | --- |
| Google Drive | Mark files available offline in Drive for desktop, select a downloaded ZIP, or use an existing rclone remote. |
| Google Photos | Download a selection from [Google Photos](https://photos.google.com/) or select one or more ZIP files from [Google Takeout](https://takeout.google.com/) together. An unpacked export folder works too. |
| iCloud Drive | Download the files in Finder, File Explorer or [iCloud Drive](https://www.icloud.com/iclouddrive/). Choose the files or folder. You can also use a compatible rclone remote. |
| iCloud Photos | In Apple Photos, choose **File → Export → Export Unmodified Original** or download originals from [iCloud Photos](https://www.icloud.com/photos/). Select the folder, files or ZIP. Include the HEIC or JPEG and the MOV from a Live Photo to review them separately. |
| Other | Choose a synced folder, files, ZIP export or configured storage remote. |

1. Choose **Files or ZIPs…** or **Folder…**. Folders include subfolders. Select ZIP files directly. The importer reads unencrypted stored or deflated media entries and skips nested archives and Apple Photos library packages.
2. Check the selection and available space. All listed files start checked. Filtering keeps existing checks. Choose **Select only shown** to limit the import to your search results.
3. Choose **Import** to review later, or **Import and analyze…** to choose local analysis stages after copying. Photos support object detection. Videos also support scene and motion analysis. Audio and video with sound support speech and sound analysis. The usual [local models](#prepare-local-models) are required for those stages.

For a direct storage connection, install [rclone](https://rclone.org/) and configure a remote outside OphanimAV with `rclone config`. Use read-only access where available. Check that `rclone listremotes` works without prompting. Choose **Browse a configured rclone remote…**, select the remote and enter a relative path such as `Camera/2025`. **List files** scans that folder recursively. A blank path lists the entire remote. Only checked media files are downloaded. Download ZIP exports separately before opening them. In the browser Lab you can also use [Google Photos Picker](lab/GOOGLE_PHOTOS.md) or [supported iCloud albums](lab/STORAGE.md#apple-icloud-drive-and-photos).

### Where copies go

Copies live under `OPHANIM_AV_DERIVED/cloud-media/`, grouped by provider and the immediate parent folder when available. Search the library by provider or filename. Keep the library on a private local filesystem with hard-link support, outside any synced folder. The importer checks SHA-256 before reusing an existing file at the same destination. Different content with the same name gets a hash suffix. Stopping keeps completed imports and discards unfinished transfers. Each import is a snapshot. Run it again for new files.

For Google Takeout, a matching `.supplemental-metadata.json` or `.json` beside the file supplies the capture time for the copy when available. Otherwise the importer uses the file or ZIP timestamp when available. The normal [recording date rules](#recording-library) still apply. The importer leaves the media bytes intact, including embedded location data, and does not copy the JSON sidecars.

## Recording library

**Add files…** and **Add folder…** catalog locations and dates. Folder imports include subfolders. Search filenames and paths, combine the **Case**, **Folder**, **From** and **To** filters, or narrow the results by analysis status.

Both dialogs open with the **Path** field selected. Type or paste a local path or a `file:///` link, then press **Enter** or click **Go** to browse there. **Ctrl+L** selects the path again. In **Add files…**, a full file path selects that file for **Open**. In **Add folder…**, use **Choose** to confirm the folder.

- **Tag a selection.** Right-click one or more filenames, or the name above playback, and choose **Add tag / case / collection**. Pick an existing label or **New tag / case / collection…**. For long lists, **Find existing…** searches by part of a name or case number. A check mark means every selected file has that label.
- **Organize recordings.** Use **Organize selection…** to remove a label or enter a known recording date. The HRTO and LTB shortcuts also search paths. A named collection matches its assigned files.
- **Check dates and sort.** Hover over a row to see the path and date source. Automatic dates come from the filename, an enclosing folder or the file's modification time, in that order. Use **Group by**, **Sort by** or the column headings to change the view.
- **Work with files.** Right-click a row or press **Shift+F10** for **Copy file**, **Copy path**, **Open containing folder**, **File details…** and analysis options.

## Review map

Open **File → Review map…**, right-click one file and choose **Review in map…**, or run `ophanim-player --review-map`. The map uses your local catalog. You can start exploring filenames and tags while it reads indexed text and detections in the background. Use **Refresh map** after importing files, changing speaker names, correcting words or completing an analysis. If indexing is paused, you can still browse and save reviews. Resume and refresh for content matches.

### Explore a case

1. Choose a tag, case or collection at the top. Each has separate ratings, notes, focus phrases and a daily goal. **Personal library** is its own review space. Clicking a tag in the chart filters the list within the current space. Use the selector at the top to change where you save a review.
2. Choose **Group by** to explore media type, tags, folders, dates, analysis status, usefulness or impact. Read the three rings from the centre outward. The labels beneath the map give their order. Wedge size represents file count. A file with multiple tags can appear in multiple wedges. Click a wedge or list entry to explore it, then click the centre to go back.
3. Add names or phrases under **My focus…**. **Show → My focus** finds mentions in filenames, indexed speech, confirmed speaker names, bookmarks and detection labels. The search box also checks paths, tags and your saved notes. A mention alone cannot identify who spoke or appeared.
4. Select a file to see up to 60 matching passages, including the first occurrence of each detection label. Double-click a passage to check the recording. Press **Ctrl+Shift+M** to return. **Use passage** attaches the selected time to your review. **Player time** uses the position of the same recording in the player. For multiple moments, save bookmarks in the player.
5. Open **Tools** or right-click a file for analysis, file details and tagging. Available tools depend on the file type, including image fingerprints, object detection, transcription, speaker confirmation and subtitle exports.

### Review in small rounds

**Quick round** takes up to five unreviewed files from the current results. A star marks each saved review, including **Needs context**. **End round** returns to your filters. Set a daily goal under **My focus…**. Each reviewed file counts once per day in that space.

Rate usefulness and potential impact separately. For example, a clear recording might be **Excellent** and also **Cuts both ways**. Use the note to explain what needs checking. **Save** keeps the review, and **Save & next** (**Ctrl+Enter**) advances to an unrated item. Each file has one current review per space. Unsaved drafts stay in memory while you browse and disappear when you quit the player. **Undo** reverses the latest review change in this space within the last 100 changes of the session. **Remove rating** clears the saved review and its note.

### How the guide learns

**For you** shows unreviewed focus matches and suggestions. The guide compares filenames, indexed words, detection labels, bookmarks and confirmed speaker names using weighted word overlap. **Similar files** lists close matches. **Compare reviewed examples** lets you inspect the examples behind a suggestion. Known copies with the same indexed SHA-256 count once. In **Personal library**, files must have the same set of tags to contribute to each other's recommendations.

The guide considers up to five nearby examples sharing at least two terms. A suggested rating or impact needs at least two agreeing examples and a majority. Each field is considered separately. **Potential concerns** includes both your saved judgments and unreviewed suggestions marked **Could hurt me** or **Cuts both ways**. The rating columns and chart show only saved decisions. Suggestions never fill in a rating, add tags or start analysis. Disable suggestions under **My focus…** to keep only manual reviews and focus matches.

All matching runs locally without an external agent. Review feedback changes recommendations without retraining the speech or vision models. A suggestion can miss the meaning of a phrase, including a denial, or conflate similar events. Check the source and surrounding context. The guide cannot determine legal significance or predict an outcome.

## Playback controls

**File → Open media…** uses the same editable path bar as **Add files…**. Direct playback starts on the original file and leaves new files out of the catalog. Existing indexed results are available when the path, size and modification time match. You can start analysis separately.

Opening several files creates a temporary queue. **Previous**, **Next** and the filename list let you move between them. Audio and video advance at the end. Photos wait for you to choose the next item.

Click the picture to give the video keyboard focus. Text fields and the library retain their normal navigation keys.

| Control | Action |
| --- | --- |
| **Ctrl+O** | Open local video, audio or photos. |
| **F9** | Switch between Player view and the full suite without restarting playback. |
| **Space** | Pause or resume audio or video with the playback area in focus. |
| **Ctrl+M** | Mute or restore sound. The volume slider applies to both video and audio. |
| **Alt+←** / **Alt+→** | Go to the previous or next item in the queue. |
| **Ctrl+R** / **Ctrl+Shift+R** | Rotate the video 90° clockwise or counterclockwise. |
| **←** / **→** | Pause and step one frame. **Settings → Left / Right arrows** also offers jumps of 1, 5, 10 or 30 seconds that preserve playback state. |
| **Ctrl + scroll** | Zoom from 1× to 8× around the pointer. Drag the enlarged image to pan. |
| **Right-click → Fill playback pane** | Expand into the black margins while preserving proportions. The pane clips the excess. Click **Fit** to see the whole frame. |
| **Ctrl+B** | Bookmark the displayed frame. |
| **Ctrl+F** | Focus transcript search. |
| **C** or **CC** | Show or hide captions. |
| **F11** or double-click | Enter or leave full screen. Move the pointer to reveal controls. **Esc** restores the window. |
| **Ctrl+Shift+S** | Save an edited video as a separate MP4. |

Drag the divider beside the library to adjust its width. Drag the horizontal handle above **Transcript** and **Analysis events** to adjust their height. Double-click the horizontal handle to reset it. The player remembers the layout and arrow setting.

Use **Theme** to select Dark, Light, Red or Blue. **Choose custom colour…** accepts a swatch or an HTML colour such as `#E97520`. **Custom dark** and **Custom light** share the saved accent. Timeline colours keep their meanings across themes.

### Bookmark a sequence

Pause on the first frame, press **Ctrl+B**, and name it *Left the room*. Repeat at the next relevant frame with *Returned to the room*. Add notes and select **Show in Analysis events** to include each entry in the **bookmark** filter.

Click a gold flag above the seek bar to pause at its frame. Right-click to edit or delete it. The arrow beside **Bookmark** lists all saved times, including flags that overlap on the timeline. **Auto-skip inactive** allows time around saved bookmarks.

## Languages and subtitles

Open **Transcript → Transcribe / translate…** or right-click a library filename. Whisper samples speech locally. Accept a suggested language, select a language manually or choose **Auto-detect with Whisper**. **Skip sample check** is useful when you already know the language.

| Goal | Settings |
| --- | --- |
| German speech with German captions | Set **Spoken language** to German and keep **Original language only**. |
| German speech with English captions | Select German and set **Also translate to** to English. |
| English transcript with German subtitles | Select **Translate the saved transcript only**, set the source to English and choose German as the target. This preserves the saved wording and timings. |
| Speech in several languages | Select **Mixed languages**. Whisper checks each window again. Choose the original speech or English subtitles. Short switches can be missed. |

**CC** toggles captions at the current playback time. Use the adjacent menu to choose the original, a translation, both together, embedded subtitles when available, or **Load subtitles…** for an external SRT or WebVTT file. The player also looks beside the recording for matching files. Audio-only recordings display captions in the playback area. Translation tracks are prepared before playback.

Click a transcript timestamp to seek. Enable **Word links** to jump to individual words when timings are available. For long recordings, disabling word links reduces the amount of text the player renders. **Retry transcript…** runs recognition again and preserves the previous transcript under `transcript-history/`.

Choose **Edit words** beside a timestamp to correct a line, even before grouping speakers. Corrections appear in the transcript, the **Corrected transcript** caption track and new SRT, WebVTT and text exports. Edited lines keep their timestamp and omit the old word links. Original files and existing translations stay intact. After a new transcription, a correction applies only if the original wording and times still match.

## Confirm speakers

Choose **Transcript → Confirm speakers…**. The first pass groups voices locally and plays an example. Treat the group count as an estimate. One person may appear in multiple groups, especially with noise or overlapping speech.

1. **Name a voice.** Listen, enter a name and press **Enter** to move to the next group. Use **Another example** if needed. Each speaker has a colour in the menus, passage table and transcript labels.
2. **Merge duplicates.** Choose the source group, set **Same voice as** to the destination and select **Merge…**. Merging Speaker 4 into Speaker 1 in a four-speaker review leaves Speakers 1, 2 and 3. Remaining voices keep their colours. Hover over the summary to see the initial estimate.
3. **Check a passage.** The **#** column numbers passages in time order. Filters preserve those numbers. Press **Ctrl+G** to jump to a line. **Uncertain only** includes weak matches, brief or overlapping speech, single examples and unmatched transcript cues.
4. **Change a single passage.** Right-click its row and choose a speaker, **New speaker…** or **Unclear / no speech**. You can also choose a voice below the table and use **Apply here** to stay on the row or **Confirm & next** (**Ctrl+Enter**) to advance. **Reopen** removes the confirmation and excludes that example from matching.
5. **Change just a few seconds.** Use **Set start** and **Set end** at the boundaries, then assign a voice. The parts before and after your selection keep their assignments. Each part must last at least 0.15 seconds.
6. **Separate two speakers on one line.** Pause where the voice changes and select **Split & assign…**. Fine-tune the time, listen to each half and choose the speakers independently. If a subtitle crosses the cut, click between their words and check **Split these words at the text cursor** to create two timed lines. Choose **Save split**. Use **Edit words…** (**F2**) to fix either line.

With the passage table focused, use **↑** and **↓** to move, **Space** to pause or play, **R** to replay and **[** and **]** to mark a section. Slow down or loop a difficult phrase, or choose **Hear context** for the surrounding audio. **Compare** plays a different confirmed example of the selected voice from this recording, then replays the current passage. When you return to a partly reviewed recording, the first unconfirmed passage opens.

**Undo** (**Ctrl+Z**) and **Redo** (**Ctrl+Shift+Z** or **Ctrl+Y**) work across sessions. Each recording keeps its last 100 review edits, including name changes, merges and word corrections. A split and its assignments and word boundary count as one edit. You can also undo and redo while the main transcript has focus.

Choose **Speaker files… → Speaker-labelled transcript → Open file** to read the full timestamped text with your saved names. You can also open the **Files** tab and double-click **Speaker-labelled transcript**. Save any name you are typing with **Enter** first.

### Learning from confirmations

**Learn from confirmations** is on by default. The player saves voice features locally as it processes the recording. It uses up to eight seconds of isolated speech per passage and skips stretches shorter than 1.2 seconds. Only confirmed assignments supply reference examples. Corrections, merges and undo update the comparisons. The underlying models stay unchanged.

Choose **Voice matches** to review suggestions or **Different speaker suggested** to focus on disagreements. A match can preselect a speaker when you open a passage. Listen before confirming. Ambiguous matches stay blank and the player never confirms a speaker automatically.

To recognize your own voice across the library, give your group a unique name, check **Remember voice** and confirm several clear examples. This makes the name available as a suggestion in other recordings with learning enabled, across all voice sets. The source recording must remain available and unchanged. Uncheck **Remember voice** on that group to stop using it across sets.

For a group of related recordings, leave **Remember voice** unchecked and select the same **Voice set…** in each one. Use a unique, consistent name for each person. Choose **No voice set** to leave. Turning off learning clears this recording's cached voice features, remembered groups and set membership while keeping names and confirmed decisions.

## Clickable timeline

Choose **Analyze timeline…** and select the analyses to run. Coloured bands appear below the seek bar. Hover for the time and available score or sound level. Click to seek to the start of an event, or right-click to choose among nearby timestamps. Paused playback stays paused.

| Colour | Detection |
| --- | --- |
| Yellow | Camera-compensated motion |
| Green | A person in a sampled frame |
| Blue | Other detected objects |
| Purple | Scene change |
| Pink | Possible crying or sobbing |
| Orange | Loud sound or a sudden increase in level |

Use **Analysis events** to search labels, tracks and notes. The list limits results per view, while the timeline covers the full recording. Photos show detected objects in the list and annotated image. For video, enable **Show annotated preview**. If processing finishes during playback, use **Files → Load finished AI preview** or enable **Switch when preview finishes**.

Sound analysis checks the first audio track. A [YAMNet model](https://huggingface.co/mydubber-org/yamnet-onnx) flags possible crying at a score of 0.35 or higher using [AudioSet classes](https://github.com/tensorflow/models/blob/master/research/audioset/yamnet/yamnet_class_map.csv). Loud-sound markers use 120 ms windows at −12 dBFS RMS or a rise of at least 12 dB above the recent median reaching −24 dBFS. Listen to the surrounding audio to check each result.

## Edit and export video

Click **↻ 90°** to turn the video clockwise. Open its arrow menu or right-click the picture and choose **Video edits** to rotate, flip, adjust brightness, contrast or gamma, and change the visible crop. **Fit entire frame** clears the crop. **Reset all edits** restores the original view. Edits stay with each file while the window is open.

**Save edited copy…** writes a separate H.264 MP4, by default in an **Ophanim edits** folder beside the source. A zoomed export uses the portion visible when saving starts at native resolution, with up to one padding pixel per axis. FFmpeg copies compatible audio and converts other tracks to AAC.

Review captions and interactive boxes are display overlays. An annotated preview already contains its drawn markings. Select the original video before exporting if you want a clean copy.

## Files and inspection

In **Files**, select a subtitle or transcript and choose **Export selected…** to save a new copy. Double-click to open it, or use **Show in folder** to locate it. Right-click a file for the same actions and **Copy path**. You can also right-click a library filename or the transcript and choose **Subtitle and transcript files**. Right-click **CC** to reach the files for the playing recording.

OphanimAV names each transcript after its recording. For example, `Interview 01.m4a` produces `Interview 01.srt`, `Interview 01.vtt` and `Interview 01.txt`. When speaker labels are available, those files include them. The plain versions use `.original`. If a name is taken in the export folder, the next copy gets a number such as `Interview 01 (2).srt`.

| Result | Example files for Interview 01 |
| --- | --- |
| Primary captions and text | `Interview 01.srt`, `Interview 01.vtt`, `Interview 01.txt` |
| Plain copies alongside speaker labels | `Interview 01.original.srt`, `Interview 01.original.vtt`, `Interview 01.original.txt` |
| Transcript data and speaker decisions | `Interview 01.json`, `Interview 01.speaker-turns.json` |
| Translations | `Interview 01.translation.en.srt`, `Interview 01.translation.de.vtt` |
| Visual review | `annotated-preview.mp4`, `detected-image.jpg`, `object-index.json`, `av-context-index.json` |
| Audio events | `sound-index.json` |
| Full indexing pass | `manifest.json`, `review-intervals.json`, `performance-metrics.json` |

Speaker files reflect saved renames, merges and corrections. **Confirmed** and **suggested** distinguish reviewed assignments from estimates. **Unassigned** marks speech with no match. Multiple voices share one subtitle until you split the words. Use the passage JSON for exact split times. Confirming a speaker leaves the transcribed words unchanged.

The file list includes matching SRT and WebVTT files beside the recording, manually loaded files, current translations and bilingual SRTs. For an embedded text stream, play the original video, right-click **CC** and choose the track to extract as SRT. Image-based subtitles require OCR.

Opening the file list prepares local copies under `review-files/` beside the catalog. New edits can create a new snapshot. Earlier copies and original files stay intact. Exports default to `exports/` beside the catalog. You can choose another destination. The catalog remembers exported paths and lists the copies while their size and modification time still match. Speaker files can contain personal names.

**Open in VLC** passes the current source or preview and the selected subtitle file when available. In bilingual mode, VLC receives the translation.

Use **Inspect** for media metadata, image SHA-256 and perceptual hashes, or Apple profile and MDM record details. The profile inspector reports field presence and hashes and distinguishes extraction from signature verification.

## Fedora setup

Start in the repository root or the extracted source folder containing `src/cloud_import.py`. If you already have a Python 3.13 environment for this player, install `pillow-heif>=1.0` there to open HEIC and HEIF photos.

Run the [installer](scripts/install-ophanim-av.sh) as a regular user. It uses `sudo` for Fedora packages and creates a Python 3.13 environment, command launchers and a desktop entry. It downloads dependencies and speaker, sound and translation models. The installer rewrites `~/.config/ophanim-av/config.env` and stops the indexing service and timer. Save existing configuration changes before reinstalling.

```bash
export OPHANIM_AV_APP_DIR="$HOME/dev/OphanimAV"
export OPHANIM_AV_SOURCE="$HOME/Videos"
export OPHANIM_AV_DERIVED="$HOME/.local/share/ophanim-av/library"
bash scripts/install-ophanim-av.sh
export PATH="$HOME/.local/bin:$PATH"
ophanim-player
```

Choose your own source and library paths. Keep the library outside the source folder. Automatic media analysis is off by default. Adding recordings to the library works independently of bulk indexing. See the [configuration example](config/config.env.example) for available settings.

### Prepare local models

Single-file transcription and language sampling use cached Whisper weights on CPU. For the default multilingual model, run this once while online after the installation above.

```bash
source "$OPHANIM_AV_APP_DIR/runtime-env.sh"
python -c 'from faster_whisper.utils import download_model; download_model("large-v3")'
```

For **Analyze timeline…** object detection, set `YOLO_MODEL` in `config.env` to an absolute path to local weights, or set `OPHANIM_AV_MODEL_DIR` to the directory containing them. With the installer defaults, the interactive detector looks for `yolo11s.pt`. The optional bulk indexer supports hardware-aware YOLO26 selection with `YOLO_MODEL=auto`. A larger `YOLO_STRIDE` samples fewer frames and can miss brief activity.

To restore a missing model, use the same shell as above and run the command for the model you need.

```bash
cd "$OPHANIM_AV_APP_DIR"
python speaker_diarization.py --install-models
python sound_events.py --install-model
python speech_languages.py --install-translation
```

Speaker review uses [sherpa-onnx](https://k2-fsa.github.io/sherpa/onnx/speaker-diarization/models.html) with pyannote segmentation and WeSpeaker embeddings on the first audio track. It works independently of optional indexer diarization. Translation uses [Whisper](https://github.com/openai/whisper), [M2M100](https://huggingface.co/facebook/m2m100_418M) and [Helsinki-NLP OPUS-MT for English to German](https://huggingface.co/Helsinki-NLP/opus-mt-en-de) under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

## Pause indexing during playback

Click the pill beside **Recording library** to pause local indexing and model work, resume it, or set the CPU limit while a player window is open. The controls also appear in **Confirm speakers** and the language and speaker analysis dialogs. Playback, existing captions, bookmarks and manual corrections stay available during a pause.

| Pill | Meaning |
| --- | --- |
| Green · Indexing | An import, indexer or analysis task is running. The percentage shows the CPU limit. |
| Red · Manual | No tasks are running. Only work you start can run. |
| Yellow · Paused | Active tasks are suspended and new work is blocked. **Pausing…** allows a database save to finish first. |
| Blue · Ready | No tasks are running and the player allows scheduled runs. The system timer and bulk analysis settings still apply. |

On Fedora, indexing and model workers share a lower-priority pool of logical CPUs. The default **25%** uses four of 16 CPUs. Choose **12%** for a smaller pool, **50%** for more throughput or **Standby · 0%** to pause work until the last player closes. With the player closed the pool uses up to half the available CPUs, capped at eight. The percentages are approximate on smaller machines. GPU use is outside this CPU limit.

**Pause until resumed** stays in effect across player restarts. **Pause for** resumes automatically when the time expires. A suspended process keeps its place and its allocated memory. Keep the worker running to resume it. Ending the process or rebooting discards unsaved progress. **Manual indexing only** skips future scheduled runs and allows explicitly requested jobs to continue.

| Terminal command | Effect |
| --- | --- |
| `ophanim-pause` or `ophanim-standby` | Pause until you resume. |
| `ophanim-timeout 15m` | Pause temporarily. Durations accept `s`, `m` or `h`. A number alone means minutes. |
| `ophanim-resume` | Resume suspended tasks. Leaving player standby this way restores the 25% limit. |
| `ophanim-index --status` | Show the current state, number of tasks and CPU setting. |
| `ophanim-index --limit 0` | Use standby whenever the player is open. Other choices are `12`, `25` and `50`. |
| `ophanim-index --manual` | Allow only manually requested tasks. |
| `ophanim-index --automatic` | Allow configured scheduled runs. This leaves the existing timer and analysis settings unchanged. |

Pause controls apply to OphanimAV indexing, imports, Whisper, translation, speaker analysis, sound and visual detection. Video exports, playback and unrelated applications run independently. Settings are stored locally in `~/.local/state/ophanim-av/`.

## Command line

Play files immediately, including paths with spaces, in a single window.

```bash
ophanim-player "/path/to/first clip.mp4" "/path/to/interview.wav" "/path/to/photo.jpg"
ophanim-player --open "file:///path/to/first%20clip.mp4"
```

Use **File → Index one recording…** or `ophanim-index --file` to check a recording's SHA-256 and reuse matching speech results when available. These examples use a single local file.

```bash
ophanim-player --select-file "/path/to/recording.mp4"
ophanim-player --analyze-file "/path/to/recording.mp4"
ophanim-index --file "/path/to/recording.mp4" --detect-language
ophanim-index --file "/path/to/recording.mp4" --language de --subtitle-language en
ophanim-index --file "/path/to/recording.mp4" --translate-existing --language de --subtitle-language fr
ophanim-index --file "/path/to/recording.mp4" --analysis objects --analysis context --analysis sounds
```

You can inspect a file directly without adding it to the library.

```bash
ophanim-player --inspect-media "/path/to/recording.mov"
ophanim-player --inspect-image "/path/to/photo.png"
ophanim-player --inspect-profile "/path/to/export.mobileconfig"
```

### Clean missing videos from the catalog

Run `ophanim-index --prune-missing --dry-run` to preview changes. Run `ophanim-index --prune-missing` to apply them. To check a single missing path, use `ophanim-index --file "/path/to/missing.mov" --dry-run` and review the output before omitting `--dry-run`.

A plain `ophanim-index` run also reconciles missing videos. Bulk analysis additionally requires `OPHANIM_AV_ENABLE_ANALYSIS=1` and an explicit start. Cleanup defers unavailable storage and ambiguous copies. It verifies a surviving copy by SHA-256 before promoting it and snapshots affected records under `prune-history/` before removal. It keeps source media and existing analysis directories.

## Privacy and storage

Desktop review runs locally. Cloud imports use your existing sync client, browser or rclone setup. Choosing **Upload selection to lab…** and confirming **Upload originals** sends the selected files to your paired server. Check the lab's provider and storage settings before sharing sensitive recordings.

The SQLite catalog stores focus phrases and associates ratings, notes, bookmarks, speaker decisions, correction history and voice features with the recording's path, size and modification time. Moving or changing the source can separate it from its review. Anyone with access to that catalog can read the review spaces. Protect the library along with the original files.

Model downloads, sign-in, remote account checks and model searches use the network. Local speaker review requires no account. Optional background pyannote diarization uses Hugging Face authentication. `ophanim-models status` checks local credentials. `ophanim-models whoami` and `ophanim-models search whisper` contact the Hub.

Automated transcripts, translations, voice matches and detections can be wrong. Check the recording and surrounding context before relying on any result. A person detection alone cannot establish identity.

## Development

The [player](src/player.py) uses PySide6, Qt Multimedia and libVLC. The [indexer](src/ophanim_av.py) handles transcription and analysis. See [launchers](scripts/launchers), [service templates](systemd), [packaging scripts](scripts/packaging) and the [installer workflow](.github/workflows/package-artifacts.yml). Platform jobs target Windows, Linux and macOS. Regenerate icon variants from [the source icon](assets/ophanimav.png) with `python3 scripts/regenerate-icons.py`.

Keep recordings, transcripts, captions, databases, model weights, tokens and machine-specific settings out of Git. Review [Security and privacy](SECURITY.md) and run the checks from the repository root using the application environment.

```bash
QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests
bash scripts/privacy-check.sh
```
