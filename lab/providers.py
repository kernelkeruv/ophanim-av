"""Single-request model reviews. Endpoints are fixed and credentials only travel in headers."""
from __future__ import annotations

import base64
import http.client
import json
import re
from contextlib import closing


def _entry(name, console, hint, resource=""):
    # Vision indicates a supported request format. Individual models may be text-only.
    return dict(name=name, console=console, hint=hint, resource=resource, vision=True)


CATALOG = {
    "openai": _entry("OpenAI", "https://platform.openai.com/api-keys", "gpt-5.4-mini"),
    "anthropic": _entry("Anthropic Claude", "https://platform.claude.com/settings/keys", "claude-sonnet-4-6"),
    "gemini": _entry("Google Gemini", "https://aistudio.google.com/apikey", "gemini-3.5-flash-lite"),
    "azure": _entry("Azure OpenAI", "https://portal.azure.com/", "Deployment name", "Azure resource name"),
    "vertex": _entry("Vertex AI Express", "https://console.cloud.google.com/vertex-ai/express", "gemini-3.5-flash-lite"),
    "bedrock": _entry("Amazon Bedrock", "https://console.aws.amazon.com/bedrock/home#/api-keys",
                      "us.amazon.nova-pro-v1:0", "AWS region (e.g. us-east-1)"),
    "mistral": _entry("Mistral", "https://console.mistral.ai/api-keys", "mistral-small-latest"),
    "groq": _entry("Groq", "https://console.groq.com/keys", "meta-llama/llama-4-scout-17b-16e-instruct"),
    "xai": _entry("xAI", "https://console.x.ai/", "grok-4.3"),
    "deepseek": _entry("DeepSeek", "https://platform.deepseek.com/api_keys", "deepseek-flash"),
    "openrouter": _entry("OpenRouter", "https://openrouter.ai/settings/keys", "openai/gpt-5.4-mini"),
}

_CHAT = {
    "mistral": ("api.mistral.ai", "/v1/chat/completions"),
    "groq": ("api.groq.com", "/openai/v1/chat/completions"),
    "deepseek": ("api.deepseek.com", "/chat/completions"),
    "openrouter": ("openrouter.ai", "/api/v1/chat/completions"),
}
_MAX_RESPONSE = 1024 * 1024
_TOKENS = 2048


class ProviderError(Exception):
    """A safe message for the reviewer, without request or response contents."""


def validate(provider: str, model: str, resource: str) -> None:
    if not isinstance(provider, str) or provider not in CATALOG:
        raise ProviderError("Select a supported provider.")
    # Only a single model ID enters a URL path. Never accept a path, endpoint or ARN.
    pattern = r"[A-Za-z0-9][A-Za-z0-9._-]*"
    if provider == "bedrock":
        pattern += r"(?::[0-9]+)?"
    elif provider in {"groq", "openrouter"}:
        pattern += r"(?:/[A-Za-z0-9][A-Za-z0-9._-]*)?(?::[A-Za-z0-9_-]+)?"
    if (not isinstance(model, str) or len(model) > 200 or ".." in model
            or not re.fullmatch(pattern, model)):
        raise ProviderError("Enter a model or deployment ID of up to 200 characters.")
    if not isinstance(resource, str):
        raise ProviderError("Check the provider settings.")
    if provider == "azure":
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,61}[a-zA-Z0-9]", resource):
            raise ProviderError("Enter the Azure OpenAI resource name without the domain.")
    elif provider == "bedrock":
        if not re.fullmatch(r"(?:af|ap|ca|eu|il|me|mx|sa|us)-(?:central|north|south|east|west|northeast|southeast)-[1-9]", resource):
            raise ProviderError("Enter a commercial AWS region such as us-east-1.")
    elif resource:
        raise ProviderError("This provider does not use a resource name.")


def _request(provider, model, resource, key, prompt, image):
    auth = {"Authorization": "Bearer " + key}
    data_url = "data:image/jpeg;base64," + image if image else None
    if provider in {"openai", "azure", "xai"}:
        host = "api.x.ai" if provider == "xai" else "api.openai.com"
        path = "/v1/responses"
        if provider == "azure":
            host = resource.lower() + ".openai.azure.com"
            path = "/openai/v1/responses"
            auth = {"api-key": key}
        parts = [{"type": "input_text", "text": prompt}]
        if image:
            parts.append({"type": "input_image", "image_url": data_url})
        return host, path, auth, dict(model=model, store=False, max_output_tokens=_TOKENS,
                                      input=[{"role": "user", "content": parts}])
    if provider == "anthropic":
        parts = [{"type": "text", "text": prompt}]
        if image:
            parts.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": image}})
        auth = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        body = dict(model=model, max_tokens=_TOKENS, messages=[{"role": "user", "content": parts}])
        return "api.anthropic.com", "/v1/messages", auth, body
    if provider in {"gemini", "vertex"}:
        host, prefix = ("aiplatform.googleapis.com", "/v1/publishers/google/models/") if provider == "vertex" else (
            "generativelanguage.googleapis.com", "/v1beta/models/")
        parts = [{"text": prompt}]
        if image:
            parts.append({"inlineData": {"mimeType": "image/jpeg", "data": image}})
        body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": {"maxOutputTokens": _TOKENS}}
        return host, prefix + model + ":generateContent", {"x-goog-api-key": key}, body
    if provider == "bedrock":
        parts = [{"text": prompt}]
        if image:
            parts.append({"image": {"format": "jpeg", "source": {"bytes": image}}})
        body = {"messages": [{"role": "user", "content": parts}], "inferenceConfig": {"maxTokens": _TOKENS}}
        return f"bedrock-runtime.{resource}.amazonaws.com", f"/model/{model}/converse", auth, body

    host, path = _CHAT[provider]
    content = prompt
    if image:
        url = data_url if provider == "mistral" else {"url": data_url}
        content = [{"type": "text", "text": prompt}, {"type": "image_url", "image_url": url}]
    body = dict(model=model, messages=[{"role": "user", "content": content}], max_tokens=_TOKENS)
    if provider == "openrouter":
        body["provider"] = {"allow_fallbacks": False, "data_collection": "deny"}
    return host, path, auth, body


def _answer(provider, data):
    """Collect visible assistant text only, excluding reasoning and tool calls."""
    if provider in {"openai", "azure", "xai"}:
        return "\n".join(part["text"] for msg in data["output"] if msg.get("type") == "message"
                         for part in msg["content"] if part.get("type") == "output_text")
    if provider == "anthropic":
        return "\n".join(part["text"] for part in data["content"] if part.get("type") == "text")
    if provider in {"gemini", "vertex"}:
        parts = data["candidates"][0]["content"]["parts"]
        return "\n".join(part["text"] for part in parts if "text" in part and not part.get("thought"))
    if provider == "bedrock":
        return "\n".join(part["text"] for part in data["output"]["message"]["content"] if "text" in part)
    return data["choices"][0]["message"]["content"]


def review(provider: str, model: str, resource: str, key: str, prompt: str, jpeg: bytes | None) -> str:
    """Send one HTTPS POST. Never follow redirects, retry, or expose remote diagnostic text."""
    validate(provider, model, resource)
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,16384}", key):
        raise ProviderError("Enter a valid provider API key without whitespace.")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 120_000:
        raise ProviderError("Use a nonempty review prompt of up to 120,000 characters.")
    if key in (model, resource) or len(key) >= 8 and any(key in value for value in (model, resource, prompt)):
        raise ProviderError("Keep the API key separate from the review and model settings.")
    if jpeg is not None and (not isinstance(jpeg, bytes) or len(jpeg) > 3 * 1024**2
                             or not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9")):
        raise ProviderError("Use a JPEG preview of up to 3 MiB.")
    image = base64.b64encode(jpeg).decode("ascii") if jpeg else None
    host, path, auth, payload = _request(provider, model, resource, key, prompt, image)
    headers = {"Content-Type": "application/json", "Accept": "application/json", **auth}
    try:
        # HTTPSConnection verifies the certificate and hostname by default. Its low-level
        # interface makes the single destination and the absence of redirects explicit.
        with closing(http.client.HTTPSConnection(host, timeout=60)) as connection:
            connection.request("POST", path, json.dumps(payload).encode(), headers)
            with connection.getresponse() as response:
                if response.status != 200:
                    message = {401: "Check the API key.", 403: "Check the key and model access.",
                               429: "Check rate limits and available credit."}.get(
                                   response.status, "Check the model, settings and provider availability.")
                    raise ProviderError(f"Provider returned HTTP {response.status}. {message}")
                raw = response.read(_MAX_RESPONSE + 1)
    except (OSError, http.client.HTTPException, ValueError):
        raise ProviderError("Could not complete the secure provider request. Check the connection.") from None
    if len(raw) > _MAX_RESPONSE:
        raise ProviderError("Provider response exceeded the size limit.")
    try:
        answer = _answer(provider, json.loads(raw))
        if not isinstance(answer, str) or not answer.strip() or key in answer:
            raise ValueError
        answer.encode("utf-8")
        return answer.strip()[:6000]
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, RecursionError):
        raise ProviderError("Provider returned no usable review text. Check the model and input.") from None
