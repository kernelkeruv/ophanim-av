# Ophanim AV Cloud Lab

Cloud Lab is the single-owner web companion to [OphanimAV Reviewer](../README.md). A private server stores each case, runs the analysis queue and serves a browser workspace for images, audio and video. You can close the browser while the server finishes queued work. A paired desktop is optional.

[Host the Lab over HTTPS](DEPLOY.md) · [Configure storage](STORAGE.md) · [Connect AI models or cloud workers](PROVIDERS.md) · [Connect a workstation](DEPLOY.md#pair-the-desktop-player)

## Review a case

1. Open your Lab address and sign in. Use the case menu to create a case with a name and optional reference.
2. Choose **Add evidence**. Upload selected files from a browser, drop files onto the workspace, or choose **Browse cloud storage**. The server reads a connected folder directly. Check the destination before confirming.
3. Select a file. **File details** shows source, intake time, media properties and the recorded SHA-256. **All metadata** includes remote paths and archive details when available. Use **Verify integrity** to compare the stored bytes against the intake hash.
4. Click the waveform or a detection timestamp to jump to a moment. Press Space to play or pause. Arrow keys step by the estimated frame duration in video or one second in audio. **Add note** saves your observation at the current playhead time. Browser stepping and playback copies can be approximate. Check critical frames in the original.
5. Choose **Run analysis** for scenes and motion or to repeat a stage. Select **Cloud Lab** to run on the server. To use a trusted machine with installed models, start its worker and select it under **Process on**. Check the results under **Detections** and inspect the job status under **Analysis history**.
6. For an optional external model review, choose **AI review → New review** and preview the proposed text and any optional JPEG. Approve the displayed request only if the receiving service is authorized for that material. AI responses are stored separately from notes. The sample preview cannot send requests.
7. Open **Activity** to review intake, verification, analysis, sharing and download requests. **Export case** downloads a JSON manifest with the case record and successful job results, including prior runs. Use **Print report / Save PDF** for a readable summary of the current findings. Download originals separately through **File actions**.

## Choose how data reaches the Lab

| Source | Workflow |
| --- | --- |
| OneDrive, Google Drive, iCloud Drive, Dropbox, S3, Azure Blob, GCS and other [supported storage](STORAGE.md) | Enable a fixed server-side folder or choose subfolders within a server-approved account. Browse and select individual files or supported ZIP exports. Credentials stay on the server. |
| Google Photos | Use [Google Photos Picker](GOOGLE_PHOTOS.md) for selected photos and videos. Google strips photo location data and transcodes video. For an export, choose delivery to Drive in Google Takeout, then select a small export ZIP from that Drive folder. The server can process it without a desktop download. A phone photo picker can also send selected files. |
| iCloud Photos | Connect a [read-only album](STORAGE.md#apple-icloud-drive-and-photos) on compatible accounts. You can also put exported unmodified originals in connected storage or use the phone photo picker. Keep both the image and MOV for Live Photos. A picker may convert media or remove metadata. |
| OphanimAV desktop | Pair the computer once. Select files and choose **File → Upload selection to lab…**. The desktop sends originals after confirmation. Notes stay with the library in which they were created. |

Cloud transfers are selected snapshots. Photo libraries have no automatic synchronization. Repeated copies of the same bytes are skipped within a case. For a ZIP, the Lab records the archive hash and original member paths. Retain the export separately with all metadata and sidecars. The Lab stores individual media, previews, analysis and notes.

## Add model APIs or compute

In **Sources & devices**, choose **Add model** for OpenAI, Anthropic Claude, Google Gemini, Azure OpenAI, Vertex AI Express, Amazon Bedrock, Mistral, Groq, DeepSeek, xAI or OpenRouter. Choose a model available to your developer account. **Cloud workers** can run the analysis queue on a trusted VM or paired computer. See [authorization, costs, data sharing and deployment](PROVIDERS.md).

## Processing and evidence limits

- Intake supports files up to 2 GiB. A remote ZIP can contain up to 200 media files and 2 GiB expanded. See [archive limits](DEPLOY.md#bring-in-a-photo-library-export). Photo inspection is limited to 50 megapixels. Playback depends on browser codecs. The server can make playback copies for additional formats up to four hours.
- Automatic inspection covers up to the first five minutes for audio levels and sampled visual changes. Additional stages cover up to the first 15 minutes, with up to 500 events per stage. Speech and object analysis require separately installed dependencies and model weights. Missing models are never fetched automatically.
- Review leads can be wrong. Embedded dates may be inaccurate or lack time zones. Intake and activity timestamps use the server clock in UTC. A SHA-256 match establishes consistency with the ingested bytes. Authenticity and pre-intake custody require independent documentation.
- The server owner controls the files and database. This is an editable storage system with a review log. It has no independent timestamp authority, immutable audit storage, multi-user permissions, legal hold or certification for court use. Establish access, retention, encryption and backup procedures before handling sensitive material. Keep original acquisitions and independent hashes.
- Use trusted processing machines. They can see case names and references and upload files. Assigning a job grants temporary download access for processing. Explicit shares and access to the device’s own newly uploaded files persist until removed. Revoke retired devices. Removing access cannot recall previous copies.

## Try a sample or run the tests

For a self-hosted test, use a separate empty data directory and append `--demo` to the native server command in the [hosting guide](DEPLOY.md#run-without-docker). It builds a short FFmpeg test pattern offline. The private preview’s **Midtown Intersection** case uses unrelated Pexels clips and stills ([3121459](https://www.pexels.com/video/3121459/), [2103099](https://www.pexels.com/video/2103099/), [854671](https://www.pexels.com/video/854671/), [852038](https://www.pexels.com/video/852038/)), synthesized noise and illustrative notes. The preview’s Demo storage is an isolated example folder. The stock footage is excluded from the source distribution.

From the repository root with the Lab environment active, run the Python suite below. The optional Chromium test also requires Node.js, Playwright, a Chromium build with H.264 support, FFmpeg and rclone. Set `PYTHON` and `CHROMIUM` to override the executables. The test creates a temporary server, generates test media and uses an isolated local storage alias.

```bash
python -m unittest discover -s lab
node lab/browser_smoke.cjs
```

The browser UI bundles the [Inter typeface](static/Inter-LICENSE.txt) and [Lucide icons](static/Lucide-LICENSE.txt). All UI resources are served by your Lab.
