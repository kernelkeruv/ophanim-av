# Security and privacy

Do not submit audio, video, transcripts, captions, screenshots containing private evidence, database files, model caches, tokens, credentials, hostnames, serial numbers or personal filesystem paths.

Keep the Lab data directory, rclone configuration, provider credentials, device tokens and exported case reports outside the repository. Use the [hosting guide](lab/DEPLOY.md) to isolate the service. The preview option bypasses application login and requires a separate authenticated owner-only gateway. Never use it for standalone hosting.

Model API keys, Photos OAuth files and the private sources volume contain credentials. Restrict them to the service account on encrypted storage. The model review API sends the text and optional JPEG you approve to the selected provider. Treat responses as untrusted. Case manifests can contain prompts, responses, transcript excerpts and account resource names. Use the [provider guide](lab/PROVIDERS.md) to review disclosure and retention before use.

Run the following command before every commit and push.

```bash
bash scripts/privacy-check.sh
```

The repository also installs the same check as a local pre-push hook.
<img width="1600" height="900" alt="image" src="https://github.com/user-attachments/assets/7ae0bb96-e5f6-4ec6-8c31-77114bea4508" />
