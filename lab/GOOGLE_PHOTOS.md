# Select media from Google Photos

The [Google Photos Picker](https://developers.google.com/photos/picker/guides/picking-experience) lets you choose individual photos and videos for an OphanimAV case. Use it on a password-protected Lab you control. The temporary owner preview has this connection disabled.

**For evidence review**, Google removes location metadata from downloaded photos and supplies a transcoded copy of each video. Motion photos import as stills. OphanimAV hashes the bytes Google delivers and records the download type in the case manifest. If you need a byte-for-byte comparison, retain the original recording and verify its digest separately. See [Google's download details](https://developers.google.com/photos/picker/guides/media-items).

## Authorize the Lab

1. In a dedicated Google Cloud project, enable the Google Photos Picker API. Configure the OAuth consent screen and add your own account as a test user if the project is in testing.
2. Use an OAuth client for that project to request only `https://www.googleapis.com/auth/photospicker.mediaitems.readonly`. For a short test, use [Google's OAuth 2.0 Playground](https://developers.google.com/oauthplayground/) with **Use your own OAuth credentials**. Create a web application client with the authorized redirect URI `https://developers.google.com/oauthplayground`.
3. Authorize the scope with your Google Photos account and exchange the authorization code. For automatic renewal, use your own OAuth client and request [offline access](https://developers.google.com/identity/protocols/oauth2/web-server#offline) during consent to obtain a refresh token. A project in testing may issue refresh tokens that expire after seven days. Never enter your Google password in the Lab.

## Set the server credential

In Bash on the trusted host, choose a private file outside the checkout and any browsable storage root. Use one of the two credential formats below.

```bash
umask 077
install -d -m 700 "$HOME/.config/ophanim-lab"
export OPHANIM_LAB_PHOTOS_TOKEN_FILE="$HOME/.config/ophanim-lab/photos.oauth"
```

**Automatic renewal.** Store a JSON object containing only `client_id`, `client_secret` and `refresh_token`. These must come from the same OAuth authorization. The following command prompts privately and writes a file readable only by the server account.

```bash
python3 - <<'PY'
import getpass, json, os, pathlib, tempfile
path = pathlib.Path(os.environ["OPHANIM_LAB_PHOTOS_TOKEN_FILE"])
data = {key: getpass.getpass(key + " ") for key in ("client_id", "client_secret", "refresh_token")}
with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as output:
    json.dump(data, output)
os.replace(output.name, path)
PY
```

The Lab contacts Google's OAuth token endpoint when a Picker operation needs a fresh access token. It caches one short-lived access token in memory. Changing the credential file invalidates that entry on the next operation. A status check never requests a token.

**Short test.** Alternatively, save just the access token on one line without a `Bearer` prefix. This option requires manual replacement when the token expires, usually after about an hour.

```bash
read -rsp 'Google Photos access token ' picker_token
printf '\n'
printf '%s\n' "$picker_token" > "$OPHANIM_LAB_PHOTOS_TOKEN_FILE"
unset picker_token
chmod 600 "$OPHANIM_LAB_PHOTOS_TOKEN_FILE"
```

For a native installation, set `OPHANIM_LAB_PHOTOS_TOKEN_FILE` in the Lab service environment to the absolute path above and restart the service once. The service account must be able to read the file.

For Docker Compose, run this from the repository root with your deployment settings. This copies the credential to the private sources volume.

```bash
docker compose -f lab/compose.yaml exec -T lab sh -ec '
  umask 077
  tmp=$(mktemp /sources/photos.XXXXXX)
  cat > "$tmp"
  mv "$tmp" /sources/photos.oauth
' < "$OPHANIM_LAB_PHOTOS_TOKEN_FILE"
```

Repeat the copy command for Compose whenever you replace the file. To disconnect, revoke access in your Google account and remove the credential from the server and any stored copies.

## Add files to a case

Open the case and choose Google Photos. Sign in to the same Google account in the picker tab, select up to 200 items, then click **Done**. Return to the Lab and confirm which supported photos and videos to import. Each download is limited to 2 GiB.

Only the selected items are available to the Lab. Picker sessions and temporary media links stay in server memory for up to 45 minutes. Restarting the Lab clears them. If Google is still processing a video, try a new selection later. Closing the picker or revoking access leaves previously imported copies in the case.
