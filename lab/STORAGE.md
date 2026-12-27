# Connect storage to a private OphanimAV Lab

A Lab imports selected originals into the active case. Analysis runs on that copy. Removing a source stops future selections through that entry. Copies already imported remain in the case.

## Set up the server

Use a dedicated service account or storage account with read access only to the intended folders, buckets or containers. Check who can add files or shortcuts to those locations. An approved root grants the Lab owner access to everything under it. Prefer a small intake folder with no shortcuts to other material.

The Lab Docker image includes the official rclone 1.76.1 binary, pinned by digest. Its build checks for the iCloud service selector. For a native server, install [rclone](https://rclone.org/install/) and check `rclone version` and `rclone help backends`. The Lab reads account names and types with `listremotes --json` and supports older builds such as Debian's 1.60 using `listremotes --long`. That older package lacks iCloud support. Seeing a configured name in either list does not confirm that the backend is installed or signed in.

On a trusted computer, use a dedicated configuration outside the checkout.

```bash
umask 077
install -d -m 700 "$HOME/.config/ophanim-lab"
export RCLONE_CONFIG="$HOME/.config/ophanim-lab/rclone.conf"
rclone config
rclone listremotes --long
rclone --ask-password=false lsjson --stat "review:Cases/Intake"
```

Create a remote named `review` for this example. The last command should identify the folder with `"IsDir": true`. For a headless server follow [rclone remote setup](https://rclone.org/remote_setup/). Keep sign-in, access tokens, keys and client secrets inside the provider's authorization flow and trusted server configuration. Protect the configuration like a password. rclone may need to write refreshed credentials. Never paste provider credentials into a Lab source name, folder, environment mapping or case.

## Choose what the owner can manage

The settings below are independent. Set either or both in the service environment. Replace example names with your remote names.

```bash
export OPHANIM_LAB_REMOTES='{"Case intake":"review:Cases/Intake"}'
export OPHANIM_LAB_STORAGE_ROOTS='{"team":"Reviews/Approved","archive":"case-bucket/Incoming"}'
```

- **Fixed sources** use `OPHANIM_LAB_REMOTES`. Each key is a display name and each value is a complete remote and folder. Only the administrator can change it. The same syntax supports other trusted rclone backends.
- **Owner-managed sources** use `OPHANIM_LAB_STORAGE_ROOTS`. Each key must identify an existing, supported rclone remote. Its value is a specific folder or object storage prefix, with no leading or trailing slash. Use a separate remote name for each approved root. The owner can choose that folder or any subfolder within it. Local disks, aliases, command backends and unlisted accounts are unavailable through this control.

Restart the native service with `RCLONE_CONFIG` and the chosen settings. For Docker, follow [Allow selected cloud folders](DEPLOY.md#allow-selected-cloud-folders) to install the configuration in the private sources volume, then recreate the Lab service with the mappings set. Keep `/sources/rclone.conf` writable by the Lab user only (mode 0600) for token refreshes. Any separate credential files must also be available at their configured paths inside the container. The Lab disables password prompts, so encrypted configurations require a secure noninteractive unlock method.

Check access from the running container with your own remote and folder. Keep command output private, especially account descriptions and folder metadata.

```bash
docker compose -f lab/compose.yaml exec -T lab rclone version
docker compose -f lab/compose.yaml exec -T lab rclone --ask-password=false listremotes --long
docker compose -f lab/compose.yaml exec -T lab rclone --ask-password=false lsjson --stat "review:Cases/Intake"
```

In the standalone Lab, open **Sources & devices → Manage folders**. Choose an approved account and enter a display name. Leave **Subfolder** blank for the approved root, or enter a relative folder such as `April/Camera 1`. For `team` above, that resolves to `team:Reviews/Approved/April/Camera 1`. Choose **Add folder**. The Lab checks the destination and saves the selection in its SQLite catalog. Object storage prefixes must have at least one entry.

Open a case and choose **Add evidence → Browse cloud storage**. Select a small sample, import it and verify its SHA-256. The browser shows up to 200 matches per query. Use a narrower folder to reduce listing time. For archive limits see [Bring in a photo library export](DEPLOY.md#bring-in-a-photo-library-export).

## Authorize a provider

Use the interactive prompts for your installed rclone version. When creating a custom OAuth app, register the exact redirect URI specified in the linked backend guide. Use a desktop or native client where indicated and approve only the needed scopes. The Lab domain is separate from rclone's sign-in flow.

| Provider | Setup |
| --- | --- |
| [Google Drive](https://rclone.org/drive/) | Choose `drive`. For a custom OAuth client use [Google Cloud Console](https://console.cloud.google.com/), enable the Drive API, configure the consent screen and create a Desktop app client. Use the read-only scope and enable `skip_shortcuts`. Select the correct shared drive if applicable. Google Photos uses a [separate flow](GOOGLE_PHOTOS.md). |
| [Microsoft OneDrive](https://rclone.org/onedrive/) | Choose `onedrive` and sign in to the intended personal or business drive. For a custom client, use [Entra app registrations](https://entra.microsoft.com/), select the appropriate tenant and add the Microsoft Graph delegated file read and offline access permissions needed by your setup. Tenant policy may require admin consent. |
| [Dropbox](https://rclone.org/dropbox/) | Choose `dropbox`. For a custom app use the [Dropbox App Console](https://www.dropbox.com/developers/apps), scoped access and the smallest suitable folder boundary. Permit metadata and content reads, then authorize the account. |
| [Amazon S3](https://rclone.org/s3/) | Choose `s3`, the provider and the correct region or compatible endpoint. Prefer an [IAM role](https://console.aws.amazon.com/iam/) with bucket listing restricted to the prefix and object reads for that prefix. Set the approved root to `bucket/prefix`. |
| [Azure Blob](https://rclone.org/azureblob/) | Choose `azureblob`. In the [Azure portal](https://portal.azure.com/) assign Storage Blob Data Reader to a managed identity at the container scope, or issue a time-limited read and list SAS. Configure the storage account in rclone. Start the approved root with the container name. |
| [Google Cloud Storage](https://rclone.org/googlecloudstorage/) | Choose `gcs` or `google cloud storage`. In [Google Cloud IAM](https://console.cloud.google.com/iam-admin) grant the service identity Storage Object Viewer on the intended bucket, then configure its credentials through rclone. Use `bucket/prefix`. |

Box, pCloud, Backblaze B2 and Swift also support owner-managed folders when their direct rclone backend is present.

### Apple iCloud Drive and Photos

Check the [iCloud backend guide](https://rclone.org/iclouddrive/) and run `rclone help backend iclouddrive` on the server. For Docker, use `docker compose -f lab/compose.yaml exec -T lab rclone help backend iclouddrive`. Choose Drive for files. Photos requires rclone 1.74.0 or newer with `--iclouddrive-service`. Use a current patched release for both configuration and service access. Configure a separate remote with `service = photos` for read-only albums. List its libraries with `rclone lsd applephotos:` and approve a specific album such as `PrimarySync/Favorites` after checking the exact name. A Live Photo may include both a still and a MOV.

This backend uses Apple account sign-in with two-factor authentication. App-specific passwords are unsupported. It can require renewed authentication after about 30 days. With Advanced Data Protection, web access and trusted-device approval may be required. Only configure it on a host trusted with that account. If your account policy or software does not support this, use a phone's file picker or export unmodified originals to an approved folder.

## Remove access

Remove owner-managed selections in the Lab. To withdraw an approved root or a fixed source, remove its mapping and restart the service. A saved selection is hidden if its authorized root or provider changes. Restoring the mapping can make it available again. Revoke credentials at the provider to terminate account access, and remove unused server credentials. Keep Lab backups and rclone caches private.
