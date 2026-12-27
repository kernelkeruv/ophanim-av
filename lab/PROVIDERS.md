# Connect models and compute to Ophanim AV Cloud Lab

Start with an owner-controlled [HTTPS Lab](DEPLOY.md). Use sample material to validate the setup. No cloud account, subscription or model credits are included. Provider API access and billing can be separate from a consumer chat subscription. The owner preview can show sample requests locally. It cannot store keys, send requests or pair an external worker.

## Choose where analysis runs

| Route | What leaves the Lab | Setup |
| --- | --- | --- |
| Cloud Lab server | No external model request | Use the normal server analysis queue |
| Paired machine | A copy of the assigned original, including embedded metadata | Pair a trusted workstation or an existing cloud VM |
| AI review API | The approved text and, if selected, one reduced JPEG | Save an API key and model in **Sources & devices → Add model** |

## Connect an API

The Compose configuration stores model settings in the private `sources` volume under `/sources/model-keys`. On a native installation, create a separate private directory as the Lab service user. Set its absolute path in the service environment and restart the Lab.

```bash
umask 077
export OPHANIM_LAB_MODEL_DIR="$HOME/.config/ophanim-lab/model-keys"
install -d -m 700 "$OPHANIM_LAB_MODEL_DIR"
```

Keep the directory outside the repository, case library, synced folders and storage roots. Keys are saved as plaintext in owner-only files. Use encrypted disks, protect backups, restrict host access and keep server logs free of request bodies. Removing a model deletes its key file and invalidates pending previews. Revoke or rotate the key at the provider too. The Lab keeps completed case records.

1. Sign in to your standalone Lab over HTTPS. Open **Sources & devices → Add model** and choose the provider.
2. Open **Developer console**. Create a restricted API key and set a spending limit where available. Copy an enabled model or deployment ID from that account. Examples in the form are hints and availability varies.
3. Enter the settings and paste the bare key into **API key**. Saving writes the connection to the server. The first approved request exercises the live connection.
4. Select a case file and choose **AI review → New review**. Enter a question and optionally include detections, transcript excerpts or a JPEG. The browser shows the exact review text and image. Verify the destination, check authorization and select **Send for review**. The provider can charge for this request.

| Provider | What to enter |
| --- | --- |
| OpenAI, xAI | API key and a Responses-compatible model ID |
| Anthropic Claude | Anthropic API key and Messages model ID |
| Google Gemini | Google AI Studio key and bare Gemini model ID |
| Vertex AI Express | Express mode API key and supported Gemini ID. Standard Vertex service-account credentials use a different authentication flow. |
| Azure OpenAI | Azure resource name without the domain, deployment name and resource key. The deployment must support the v1 Responses API. |
| Amazon Bedrock | Bedrock API key, commercial AWS region and Converse model ID or inference profile ID. Use a bare ID. Cross-region profiles may transfer data across regions. |
| Mistral, Groq, DeepSeek | Provider key and supported chat model ID |
| OpenRouter | Key and provider/model ID. OpenRouter may route requests to downstream providers. Fallback routes are disabled and routes that collect data are excluded. |

Use a vision-capable model for JPEG input. Text includes the question, file type, playhead position and available technical measurements. Additional selections include up to 20 non-speech detections, 20 speech excerpts and one JPEG of the photo or video frame. Frame selection can be approximate. Audio review uses measurements and optional transcript excerpts. The API never receives a full recording through this control. Visible content and text can still identify people. Review authorization, provider retention, region and confidentiality rules before sending.

Previews expire after five minutes and can be submitted once. A failed or interrupted request may have reached the service. Check the provider before trying again. The Lab does not retry automatically. AI responses are review leads, separate from notes and detections. Verify them against originals. The JSON manifest contains the prompt, model, resource or region, timestamps, optional JPEG hash, response or failure. The displayed response is limited to 6,000 characters. Protect exports accordingly.

## Pair a cloud worker

Use an existing private Linux VM on [Azure](https://portal.azure.com/), [Google Compute Engine](https://console.cloud.google.com/compute/instances), [AWS EC2](https://console.aws.amazon.com/ec2/) or a similar host. The Lab does not create VMs or start billing. The worker needs an outbound HTTPS route to the Lab, encrypted temporary storage and no public inbound service. Cloud costs apply while you run the VM. Use a separate device identity per machine.

From the matching source checkout on the VM, build the worker and save the token in a private Docker volume. Replace the sample hostname. In the Lab choose **Sources & devices → Pair device**. Enter the token at the interactive prompt.

```bash
docker build -f lab/Dockerfile --target worker -t ophanim-worker .
docker volume create ophanim-worker-pairing
docker run --rm -it --cap-drop ALL --security-opt no-new-privileges \
  -v ophanim-worker-pairing:/data ophanim-worker pair --url https://lab.example.invalid
docker run -d --name ophanim-worker --restart unless-stopped --read-only \
  --cap-drop ALL --security-opt no-new-privileges \
  -v ophanim-worker-pairing:/data:ro -v ophanim-worker-scratch:/work ophanim-worker work
```

Select **Run analysis → Process on** and choose that worker. The container includes CPU inspection, scenes and motion. To use supported GPUs or offline speech and object models, follow [Optional model analysis](DEPLOY.md#optional-model-analysis) on a machine with the necessary drivers, dependencies and weights. The worker verifies the downloaded original and returns structured results. Scratch storage can retain sensitive data after an interruption. Protect the pairing and scratch volumes. Revoke retired workers and stop unused VMs in the cloud console.

On a Mac use the [native companion](DEPLOY.md#pair-the-desktop-player). Pairing runs OphanimAV on that computer. This Lab does not implement a native Apple Intelligence application or provide an Apple Private Cloud Compute endpoint.

See also [cloud storage](STORAGE.md) and [Google Photos Picker](GOOGLE_PHOTOS.md).
