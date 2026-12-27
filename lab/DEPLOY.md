# Host your own OphanimAV Lab

The Lab stores original media, analysis, notes and a SQLite catalog on a server you control. It has one owner account. Run one Lab process per data directory on a local disk. Use encrypted storage and backups, and leave space for temporary uploads and playback copies as well as originals.

## Prepare the host

Use a dedicated HTTPS hostname. Point its DNS records at the host and allow inbound TCP ports 80 and 443 for Caddy. Keep port 3000 private. Caddy handles certificates and redirects HTTP to HTTPS. Use a trusted host with up-to-date security patches.

Run the commands from the repository root as an unprivileged Linux user. Replace `lab.example.invalid` with your hostname, without a scheme, port or trailing slash. Keep the same environment settings for future updates.

```bash
umask 077
install -d -m 700 "$HOME/.config/ophanim-lab"
export OPHANIM_LAB_DOMAIN=lab.example.invalid
export OPHANIM_LAB_UID="$(id -u)"
export OPHANIM_LAB_PASSWORD_FILE="$HOME/.config/ophanim-lab/password"
test -e "$OPHANIM_LAB_PASSWORD_FILE" || openssl rand -hex 32 > "$OPHANIM_LAB_PASSWORD_FILE"
chmod 600 "$OPHANIM_LAB_PASSWORD_FILE"
```

Save the generated password in a password manager. Keep the file outside the checkout. The server reads it at startup. Leave `OPHANIM_LAB_PASSWORD` unset when using a file. Never enable `--owner-preview` on a self-hosted server. That option bypasses owner login.

## Start with Docker Compose

Use Docker Engine and Compose v2. On a standard Linux Docker installation, the image uses the UID above so it can read the mounted password. If you use user namespaces, check how the container UID maps to the owner of the secret. Keep that mapping stable for the lifetime of the volumes.

```bash
docker compose -f lab/compose.yaml config --quiet
docker compose -f lab/compose.yaml up -d --build
docker compose -f lab/compose.yaml ps
```

Once DNS and TLS are ready, an unauthenticated request should return **401**.

```bash
curl -sS -o /dev/null -w '%{http_code}\n' "https://$OPHANIM_LAB_DOMAIN/api/state"
```

Open the HTTPS address in a browser and sign in. Import a short, non-sensitive sample, verify its SHA-256 and check playback. Restart the Lab and sign in again to verify that the case persists. Restarts invalidate browser sessions.

## Run without Docker

Install Python 3.13, FFmpeg with ffprobe, H.264 and MP3 encoding support, and Caddy 2. Install rclone if using remote folders. Use the password and hostname settings above.

```bash
export OPHANIM_LAB_ORIGIN="https://$OPHANIM_LAB_DOMAIN"
export LAB_HOME="$HOME/.local/share/ophanim-lab"
install -d -m 700 "$LAB_HOME/data"
python3.13 -m venv "$LAB_HOME/venv"
"$LAB_HOME/venv/bin/python" -m pip install -r lab/requirements.txt
"$LAB_HOME/venv/bin/python" lab/server.py --data "$LAB_HOME/data"
```

The service listens on `127.0.0.1:3000`. Configure your service manager to run that final command on boot with absolute paths and the same environment. Run Caddy as a separate service with [Caddyfile](Caddyfile) and only the `OPHANIM_LAB_DOMAIN` setting. The upstream defaults to loopback. Check the HTTPS response and sample import as above.

## Allow selected cloud folders

The server can copy selected recordings and ZIP exports directly from an enabled storage folder. See [storage setup](STORAGE.md) for OneDrive, Google Drive, iCloud Drive, iCloud Photos albums, Dropbox and object storage. Set `OPHANIM_LAB_STORAGE_ROOTS` to allow the owner to manage subfolders. Google Photos has a separate [Picker API setup](GOOGLE_PHOTOS.md). The Lab copies only selected media. It does not continuously mirror a photo library.

To let the Lab fetch media from Google Drive or another rclone provider, prepare a dedicated rclone configuration on a trusted machine. Prefer read-only access at the provider. The Lab needs a remote that can list and read files without an interactive prompt.

```bash
export RCLONE_CONFIG="$HOME/.config/ophanim-lab/rclone.conf"
rclone config
rclone --ask-password=false lsjson --stat "review:Intake"
export OPHANIM_LAB_REMOTES='{"Google Drive":"review:Intake"}'
```

This example assumes a configured remote named `review` with an `Intake` folder. For an existing configuration, set `RCLONE_CONFIG` to its private file and skip `rclone config`. The JSON maps display names to fixed remote folders. Use a specific folder for each source. The browser can select only listed files within those roots.

For Compose, copy the dedicated configuration into the private `sources` volume once. It stays writable for provider token refreshes. Recreate the service to load the allowlist.

```bash
docker compose -f lab/compose.yaml exec -T lab sh -ec '
  umask 077
  test ! -e "$RCLONE_CONFIG"
  cat > "$RCLONE_CONFIG"
' < "$RCLONE_CONFIG"
docker compose -f lab/compose.yaml up -d --force-recreate lab
```

For a native service, set both variables in the Lab service environment and restart it. To remove browser access, remove the alias and restart or recreate the service. Revoke provider access separately. Imported copies remain on the server.

## Bring in a photo library export

- For Google Photos, choose Google Photos in [Google Takeout](https://takeout.google.com/), select relevant albums, choose ZIP and delivery to Google Drive. Use small parts, for example 1 GB. Grant the server access to the folder containing those files. Check that the folder contains only material authorized for this Lab.
- For iCloud Photos, export unmodified originals or download originals using Apple’s service. Put the exported files or ZIP in a connected folder. iCloud Drive can be used directly with an rclone installation that supports your account and its authentication requirements. Otherwise, use another configured remote or your browser’s file picker. Include both components of a Live Photo if available.
- Open **Add evidence → Browse cloud storage**, check the files or ZIPs and confirm the import. A selected ZIP imports all supported media inside it. The server records the ZIP SHA-256 and member paths, then closes its temporary copy. Keep the original archive and sidecar files in protected storage. The Lab reads capture dates from media tags. JSON sidecars are excluded from the case.

The browser lists up to 200 matches per folder query. Use a subfolder or a narrower source for large exports. Each file or ZIP can be up to 2 GiB. Use ordinary single-part ZIPs with stored or deflated entries, up to 200 media files, 4,096 entries, 4 MiB of directory metadata and 2 GiB expanded. ZIP64, split volumes and ratios over 200 to 1 are rejected. Supported members are ingested separately. Check the summary for skipped duplicates or failures.

## Pair the desktop player

In **Sources & devices → Pair device**, name your computer. From the same version of the OphanimAV source on that machine, run the commands below. Enter the device token only at the prompt. Replace the hostname with the Lab address. The Fedora installer also provides `ophanim-device` in place of `python lab/device.py`.

```bash
python lab/device.py pair --url https://lab.example.invalid
python lab/device.py cases
```

In the player, select recordings, open **File → Upload selection to lab…** and verify the destination. Only the selected originals are copied. To retrieve a file, grant access from its **File actions** menu, then use `python lab/device.py pull EVIDENCE_ID --derived "$OPHANIM_AV_DERIVED"` with your private library path. Each device can see all case names and references, upload files, and download its own newly added originals and any explicitly shared or assigned to it. Revoke access from **Sources & devices** if the machine or its token is lost. Revocation cannot recall files already downloaded.

## External APIs and compute workers

[Connect models and cloud compute](PROVIDERS.md) covers API keys, Azure, Google Cloud, AWS, paired computers and the separate worker container. Compose uses a private model key directory under `/sources`. Native deployments must set `OPHANIM_LAB_MODEL_DIR` to use saved connections. Protect all credentials separately from case backups. Before approving an external review, check the prompt, any image, the model, the recipient’s retention rules and expected costs.

## Optional model analysis

The base installation handles image inspection, audio levels, scene changes and motion. For speech and object detection, pair a trusted machine with the [desktop dependencies](../requirements.in) and locally installed models. Assigning a job grants that machine access to the original. The worker downloads a temporary copy and returns structured results.

On the worker, set `WHISPER_MODEL` to a cached faster-whisper model name or its directory and `YOLO_MODEL` to a trusted local weights file. CPU is the default. Set `OPHANIM_LAB_DEVICE=cuda` only on a compatible installation. On the paired computer, start the worker and leave it running.

```bash
python lab/device.py work
```

Choose **Run analysis** in the browser and select the worker under **Process on**. The device connects outbound, checks the original’s SHA-256 and sends back the result. Its temporary access ends at completion or after two hours. Use trusted workers only. A worker can submit incorrect findings.

## Back up and update

Stop the Lab before backing up. Save the complete `library` volume or native data directory, including any SQLite journal files. Protect the `sources` volume, password file and Caddy certificate data separately. The `scratch` volume can contain sensitive temporary data. Exclude it from backups. Test a restore in a separate private installation.

For Compose, set `BACKUP_DIR` to a private encrypted directory outside the checkout before running these commands.

```bash
docker compose -f lab/compose.yaml stop
docker compose -f lab/compose.yaml run --rm -T --no-deps lab tar -C /data -cf - . \
  > "${BACKUP_DIR:?Choose a backup directory}/ophanim-$(date -u +%Y%m%dT%H%M%SZ).tar"
docker compose -f lab/compose.yaml up -d
```

Keep the Compose project name and volumes across upgrades. After taking a backup, update the checkout, pull Caddy and rebuild. Avoid `docker compose down -v`, which deletes the volumes. To rotate the password, replace its file and recreate the Lab container. Revoke any untrusted paired devices separately.

```bash
docker compose -f lab/compose.yaml pull caddy
docker compose -f lab/compose.yaml build --pull
docker compose -f lab/compose.yaml up -d
```
