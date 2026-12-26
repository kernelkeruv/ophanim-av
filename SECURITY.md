# Security and privacy

Do not submit audio, video, transcripts, captions, screenshots containing private evidence, database files, model caches, tokens, credentials, hostnames, serial numbers or personal filesystem paths.

Keep the Lab data directory, rclone configuration, provider credentials, device tokens and exported case reports outside the repository. Use the [hosting guide](lab/DEPLOY.md) to isolate the service. The preview option bypasses application login and requires a separate authenticated owner-only gateway. Never use it for standalone hosting.

Run the following command before every commit and push.

```bash
bash scripts/privacy-check.sh
```

The repository also installs the same check as a local pre-push hook.
<img width="1600" height="900" alt="image" src="https://github.com/user-attachments/assets/7ae0bb96-e5f6-4ec6-8c31-77114bea4508" />
