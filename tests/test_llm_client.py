"""How GeminiLLMClient reaches Gemini: API key (Developer API) or Vertex AI with Google sign-in (offline)."""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import llm_client  # noqa: E402
from app.llm_client import GeminiLLMClient  # noqa: E402


def _reply(seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = {"candidates": [{"content": {"parts": [{"text": json.dumps({"ok": True})}]}}]}
        return httpx.Response(200, json=body)
    return handler


class TestGeminiAuth(unittest.TestCase):
    def test_api_key_goes_to_developer_api_in_a_header(self) -> None:
        seen: list = []
        llm = GeminiLLMClient(api_key="k", model="m", transport=httpx.MockTransport(_reply(seen)))
        self.assertEqual(asyncio.run(llm.generate_json("s", "u")), {"ok": True})
        req = seen[0]
        self.assertEqual(req.url.host, "generativelanguage.googleapis.com")
        self.assertTrue(req.url.path.endswith("/models/m:generateContent"))
        self.assertEqual(req.headers["x-goog-api-key"], "k")
        self.assertNotIn("authorization", req.headers)
        self.assertNotIn("k", str(req.url.query))

    def test_no_key_uses_vertex_with_google_sign_in(self) -> None:
        seen: list = []
        llm = GeminiLLMClient(api_key="", model="m", transport=httpx.MockTransport(_reply(seen)))
        llm.project, llm.location = "", "global"
        with mock.patch.object(llm_client, "_adc_token_and_project", return_value=("tok", "my-proj")):
            self.assertEqual(asyncio.run(llm.generate_json("s", "u")), {"ok": True})
        req = seen[0]
        self.assertEqual(req.url.host, "aiplatform.googleapis.com")
        self.assertEqual(req.url.path,
                         "/v1/projects/my-proj/locations/global/publishers/google/models/m:generateContent")
        self.assertEqual(req.headers["authorization"], "Bearer tok")
        self.assertNotIn("x-goog-api-key", req.headers)

    def test_vertex_regional_endpoint_and_project_override(self) -> None:
        seen: list = []
        llm = GeminiLLMClient(api_key="", model="m", transport=httpx.MockTransport(_reply(seen)))
        llm.project, llm.location = "override", "us-central1"
        with mock.patch.object(llm_client, "_adc_token_and_project", return_value=("tok", "adc-proj")):
            asyncio.run(llm.generate_json("s", "u"))
        self.assertEqual(seen[0].url.host, "us-central1-aiplatform.googleapis.com")
        self.assertIn("/projects/override/locations/us-central1/", seen[0].url.path)

    def test_vertex_without_a_project_fails_clearly(self) -> None:
        llm = GeminiLLMClient(api_key="", model="m", transport=httpx.MockTransport(_reply([])))
        llm.project = ""
        with mock.patch.object(llm_client, "_adc_token_and_project", return_value=("tok", "")):
            with self.assertRaisesRegex(RuntimeError, "GOOGLE_CLOUD_PROJECT"):
                asyncio.run(llm.generate_json("s", "u"))


if __name__ == "__main__":
    unittest.main()
