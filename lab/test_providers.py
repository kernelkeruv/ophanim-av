"""Offline contract checks. Every HTTPS connection is replaced before requests are built."""
import base64
import json
from pathlib import Path
import secrets
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import providers


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.connect = self.enterContext(patch("providers.http.client.HTTPSConnection"))
        self.connection = self.connect.return_value
        self.response = self.connection.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.secret = secrets.token_urlsafe(32)
        self.prompt = "Summarize the supplied observations."
        self.jpeg = b"\xff\xd8sample\xff\xd9"
        self.encoded = base64.b64encode(self.jpeg).decode()
        self.url = "data:image/jpeg;base64," + self.encoded

    def review(self, provider="openai", image=True):
        model = "my-deployment" if provider == "azure" else providers.CATALOG[provider]["hint"]
        resource = {"azure": "review-lab", "bedrock": "us-east-1"}.get(provider, "")
        return providers.review(provider, model, resource, self.secret, self.prompt, self.jpeg if image else None)

    def exchange(self, provider, expected_host, expected_path, reply, header="Authorization", image=True):
        self.connect.reset_mock()
        self.response.read.return_value = json.dumps(reply).encode()
        self.assertEqual(self.review(provider, image), "Answer")
        self.connect.assert_called_once_with(expected_host, timeout=60)
        self.connection.request.assert_called_once()
        method, path, data, headers = self.connection.request.call_args.args
        self.assertEqual((method, path), ("POST", expected_path))
        self.assertEqual(headers[header], ("Bearer " if header == "Authorization" else "") + self.secret)
        self.assertNotIn(self.secret, path + data.decode())
        self.assertNotIn(self.prompt, path)
        self.assertIn(self.prompt, data.decode())
        self.assertEqual(self.encoded in data.decode(), image)
        self.connection.close.assert_called_once()
        return json.loads(data)

    def test_responses_protocols(self):
        reply = {"output": [{"type": "reasoning"}, {"type": "message", "content": [
            {"type": "other", "text": "skip"}, {"type": "output_text", "text": "Answer"}]}]}
        for provider, host, path, header in (
                ("openai", "api.openai.com", "/v1/responses", "Authorization"),
                ("azure", "review-lab.openai.azure.com", "/openai/v1/responses", "api-key"),
                ("xai", "api.x.ai", "/v1/responses", "Authorization")):
            with self.subTest(provider=provider):
                body = self.exchange(provider, host, path, reply, header)
                self.assertFalse(body["store"])
                self.assertEqual(body["input"][0]["content"][1], {"type": "input_image", "image_url": self.url})
                if provider == "azure":
                    self.assertEqual(body["model"], "my-deployment")

    def test_anthropic_google_and_bedrock_protocols(self):
        body = self.exchange("anthropic", "api.anthropic.com", "/v1/messages", {"content": [
            {"type": "thinking", "thinking": "skip"}, {"type": "text", "text": "Answer"}]}, "x-api-key")
        self.assertEqual(self.connection.request.call_args.args[3]["anthropic-version"], "2023-06-01")
        self.assertEqual(body["messages"][0]["content"][1]["source"]["data"], self.encoded)
        for provider, host, prefix in (("gemini", "generativelanguage.googleapis.com", "/v1beta/models/"),
                                       ("vertex", "aiplatform.googleapis.com", "/v1/publishers/google/models/")):
            with self.subTest(provider=provider):
                reply = {"candidates": [{"content": {"parts": [{"thought": True, "text": "skip"},
                                                               {"text": "Answer"}]}}]}
                body = self.exchange(provider, host, prefix + providers.CATALOG[provider]["hint"] + ":generateContent",
                                     reply, "x-goog-api-key")
                self.assertEqual(body["contents"][0]["parts"][1]["inlineData"]["data"], self.encoded)
        body = self.exchange("bedrock", "bedrock-runtime.us-east-1.amazonaws.com",
                             "/model/us.amazon.nova-pro-v1:0/converse",
                             {"output": {"message": {"content": [{"text": "Answer"}]}}})
        self.assertEqual(body["messages"][0]["content"][1]["image"]["source"]["bytes"], self.encoded)

    def test_chat_protocols_and_text_only(self):
        reply = {"choices": [{"message": {"content": "Answer", "reasoning_content": "skip"}}]}
        for provider, host, path in (("groq", "api.groq.com", "/openai/v1/chat/completions"),
                                     ("mistral", "api.mistral.ai", "/v1/chat/completions"),
                                     ("deepseek", "api.deepseek.com", "/chat/completions"),
                                     ("openrouter", "openrouter.ai", "/api/v1/chat/completions")):
            with self.subTest(provider=provider):
                body = self.exchange(provider, host, path, reply)
                url = body["messages"][0]["content"][1]["image_url"]
                self.assertEqual(url, self.url if provider == "mistral" else {"url": self.url})
                plain = self.exchange(provider, host, path, reply, image=False)
                self.assertEqual(plain["messages"][0]["content"], self.prompt)
                if provider == "openrouter":
                    self.assertFalse(body["provider"]["allow_fallbacks"])

    def test_invalid_configuration_rejected_before_connecting(self):
        for provider, model, resource in (
                ("unknown", "model", ""), ("gemini", "models/another", ""), ("vertex", "../path", ""),
                ("gemini", "model?key=other", ""), ("bedrock", "test", "us-east-1.invalid"),
                ("azure", "deployment", "host@external.invalid"), ("azure", "deployment", ""),
                ("openai", "model", "https://example.invalid/"), ("openrouter", "https://example.invalid", ""),
                ("groq", "a" * 201, ""), ("xai", "model\r\n", "")):
            with self.subTest(provider=provider), self.assertRaises(providers.ProviderError):
                providers.review(provider, model, resource, self.secret, self.prompt, None)
        for key, prompt, image in (("", self.prompt, None), ("line\nbreak", self.prompt, None),
                                   (self.secret, self.secret, self.jpeg), (self.secret, "", None),
                                   (self.secret, self.prompt, b"not a JPEG")):
            with self.assertRaises(providers.ProviderError):
                providers.review("openai", "model", "", key, prompt, image)
        self.connect.assert_not_called()

    def test_redirect_errors_and_timeouts_never_retry_or_expose_diagnostics(self):
        self.response.read.return_value = self.secret.encode()
        for status in (301, 302, 307, 308, 401, 403, 429, 500):
            with self.subTest(status=status), self.assertRaises(providers.ProviderError) as error:
                self.connect.reset_mock()
                self.response.status = status
                self.review()
            self.assertNotIn(self.secret, str(error.exception))
            self.connection.request.assert_called_once()
            self.response.read.assert_not_called()
        self.connection.request.side_effect = TimeoutError(self.secret)
        with self.assertRaises(providers.ProviderError) as error:
            self.review()
        self.assertNotIn(self.secret, str(error.exception))

    def test_text_and_response_size_limits(self):
        def chat(content):
            return json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        for data in (b"bad JSON", b"{}", b"null", chat(None), chat(self.secret), chat("a" * 1_048_576)):
            self.response.read.return_value = data
            with self.assertRaises(providers.ProviderError) as error:
                self.review("deepseek")
            self.assertNotIn(self.secret, str(error.exception))
        self.response.read.return_value = chat("a" * 7000)
        self.assertEqual(self.review("deepseek"), "a" * 6000)
        self.response.read.assert_called_with(1_048_577)
