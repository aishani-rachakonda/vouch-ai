"""Async Gemini REST client (default model: gemini-4-neon) with multimodal image support, tool calling, and usage tracking.

Two ways to reach Gemini, same request format:
  * API key (LLM_API_KEY): the Gemini Developer API.
  * No key: Vertex AI in a Google Cloud project, signed in with Application Default Credentials
    (`gcloud auth application-default login` locally, the service account on Cloud Run).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

_ADC_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
_adc_lock = threading.Lock()
_adc_state: Dict[str, Any] = {}


def _adc_token_and_project() -> Tuple[str, str]:
    """Return a fresh access token and project from Application Default Credentials (blocking)."""
    try:
        import google.auth
        from google.auth.transport.requests import Request
    except ImportError as exc:  # pragma: no cover - dependency is in requirements.txt
        raise RuntimeError("google-auth is not installed; run `pip install -r requirements.txt`.") from exc
    with _adc_lock:
        if "creds" not in _adc_state:
            try:
                creds, project = google.auth.default(scopes=_ADC_SCOPES)
            except Exception as exc:
                raise RuntimeError(
                    "No Gemini credentials: set LLM_API_KEY, or run `gcloud auth application-default login` "
                    "to use Vertex AI in your Google Cloud project."
                ) from exc
            _adc_state.update(creds=creds, project=project or "")
        creds = _adc_state["creds"]
        if not creds.valid:
            creds.refresh(Request())
        return creds.token, _adc_state["project"]


_DATA_URI_RE = re.compile(r"^data:(?P<mime>image/[a-zA-Z0-9.+-]+);base64,(?P<data>.+)$", re.DOTALL)


@dataclass
class TokenUsageAccumulator:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    calls: int = 0

    def add(self, usage_meta: Optional[Dict[str, Any]]) -> None:
        if not usage_meta:
            return
        prompt = int(usage_meta.get("promptTokenCount") or 0)
        completion = int(usage_meta.get("candidatesTokenCount") or 0)
        total = int(usage_meta.get("totalTokenCount") or (prompt + completion))
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.total_tokens += total
        self.calls += 1

    def to_dict(self, model: str) -> Dict[str, Any]:
        est_cost_usd = round(
            # $3 per million input tokens, $15 per million output (the rates in DESIGN.md)
            (self.prompt_tokens * 3.00 + self.completion_tokens * 15.00) / 1_000_000,
            6,
        )
        return {
            "model": model,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "llm_calls": self.calls,
            "estimated_cost_usd": est_cost_usd,
        }


def extract_json_object(text: str) -> Dict[str, Any]:
    """Robustly parse a JSON object from model text output."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        parsed = json.loads(cleaned[start : end + 1])
        if isinstance(parsed, dict):
            return parsed

    raise ValueError(f"Model did not return a valid JSON object: {text[:300]!r}")


async def _image_to_gemini_part(
    image_ref: str,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> Optional[Dict[str, Any]]:
    """Convert a base64 data URI or public HTTP(S) image URL into a Gemini inlineData part."""
    ref = image_ref.strip()
    if not ref:
        return None

    match = _DATA_URI_RE.match(ref)
    if match:
        return {
            "inlineData": {
                "mimeType": match.group("mime"),
                "data": match.group("data").strip(),
            }
        }

    if ref.startswith(("http://", "https://")):
        try:
            client_kwargs: Dict[str, Any] = {
                "timeout": httpx.Timeout(8.0),
                "follow_redirects": True,
            }
            if transport is not None:
                client_kwargs["transport"] = transport
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.get(ref, headers={"User-Agent": "VouchVisionBot/1.0"})
                resp.raise_for_status()
                ctype = (resp.headers.get("content-type") or "image/jpeg").split(";")[0].strip()
                if not ctype.startswith("image/"):
                    ctype = "image/jpeg"
                b64 = base64.b64encode(resp.content).decode("ascii")
                return {"inlineData": {"mimeType": ctype, "data": b64}}
        except Exception as exc:
            logger.warning("Failed to fetch remote image %r: %s", ref, exc)
            return None

    return None


class GeminiLLMClient:
    """Lightweight async client for Gemini generateContent (multimodal JSON + native tool calling)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout_s: float = 90.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.llm_api_key
        self.model = model or settings.llm_model
        self.base_url = (base_url or settings.gemini_base_url).rstrip("/")
        self.project = settings.gcp_project
        self.location = settings.gcp_location
        self.timeout_s = timeout_s
        self._transport = transport

    @property
    def uses_vertex(self) -> bool:
        return not self.api_key

    def _endpoint(self, model: Optional[str] = None, project: str = "") -> str:
        name = model or self.model
        if not self.uses_vertex:
            return f"{self.base_url}/models/{name}:generateContent"
        host = "aiplatform.googleapis.com" if self.location == "global" else f"{self.location}-aiplatform.googleapis.com"
        return (f"https://{host}/v1/projects/{project}/locations/{self.location}"
                f"/publishers/google/models/{name}:generateContent")

    async def _auth(self) -> Tuple[Dict[str, str], str]:
        """Request headers and endpoint project for this call."""
        if not self.uses_vertex:
            # Key in a header, never the URL, so it can't end up in request logs.
            return {"Content-Type": "application/json", "x-goog-api-key": self.api_key}, ""
        token, adc_project = await asyncio.to_thread(_adc_token_and_project)
        project = self.project or adc_project
        if not project:
            raise RuntimeError("No Google Cloud project for Vertex AI: set GOOGLE_CLOUD_PROJECT in .env.")
        return {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}, project

    async def _post(self, payload: Dict[str, Any], model: Optional[str] = None) -> Dict[str, Any]:
        headers, project = await self._auth()
        client_kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(self.timeout_s)}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        last_exc: Optional[Exception] = None
        # Vertex AI's shared capacity answers bursts with 429 for a few seconds, so back off exponentially.
        attempts = 5
        for attempt in range(attempts):
            last = attempt == attempts - 1
            try:
                async with httpx.AsyncClient(**client_kwargs) as client:
                    resp = await client.post(self._endpoint(model, project), headers=headers, json=payload)
                    if resp.status_code in (429, 500, 502, 503, 504) and not last:
                        wait = 2.0 * (2 ** attempt) + random.uniform(0, 1)  # ~2, 4, 8, 16 s
                        logger.warning("Gemini API HTTP %s on attempt %d, retrying in %.0fs...",
                                       resp.status_code, attempt + 1, wait)
                        await asyncio.sleep(wait)
                        continue
                    if resp.status_code >= 400:
                        raise RuntimeError(
                            f"Gemini API HTTP {resp.status_code} ({model or self.model}): {resp.text[:400]}"
                        )
                    return resp.json()
            except (httpx.ReadTimeout, httpx.ConnectTimeout) as exc:
                last_exc = exc
                if not last:
                    logger.warning("Gemini API timeout on attempt %d, retrying...", attempt + 1)
                    continue
                raise RuntimeError(f"Gemini API timed out after {self.timeout_s}s: {exc}") from exc
        raise RuntimeError(f"Gemini API request failed: {last_exc}")

    async def _post_stream(self, payload: Dict[str, Any], model: Optional[str],
                           on_thought: Callable[[str], None]) -> Dict[str, Any]:
        """Like _post, but streamed: each thought summary goes to on_thought as it arrives.
        Returns the same shape as _post (one candidate with all parts merged, plus usageMetadata)."""
        headers, project = await self._auth()
        url = self._endpoint(model, project).replace(":generateContent", ":streamGenerateContent") + "?alt=sse"
        client_kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(self.timeout_s)}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        for attempt in range(3):
            thought_buf, text_parts, usage_meta = "", [], None
            async with httpx.AsyncClient(**client_kwargs) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                        await asyncio.sleep(2.0 * (2 ** attempt) + random.uniform(0, 1))
                        continue
                    if resp.status_code >= 400:
                        body = (await resp.aread()).decode(errors="replace")
                        raise RuntimeError(f"Gemini API HTTP {resp.status_code} ({model or self.model}): {body[:400]}")
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        try:
                            chunk = json.loads(line[5:].strip())
                        except ValueError:
                            continue
                        usage_meta = chunk.get("usageMetadata") or usage_meta
                        for cand in (chunk.get("candidates") or [])[:1]:
                            for part in (cand.get("content") or {}).get("parts") or []:
                                if not isinstance(part, dict) or "text" not in part:
                                    continue
                                if part.get("thought"):
                                    # A new summary starts with a bold title; send the previous one on.
                                    if part["text"].lstrip().startswith("**") and thought_buf.strip():
                                        on_thought(thought_buf.strip())
                                        thought_buf = ""
                                    thought_buf += part["text"]
                                else:
                                    if thought_buf.strip():
                                        on_thought(thought_buf.strip())
                                        thought_buf = ""
                                    text_parts.append(part["text"])
            if thought_buf.strip():
                on_thought(thought_buf.strip())
            return {"candidates": [{"content": {"role": "model", "parts": [{"text": "".join(text_parts)}]}}],
                    "usageMetadata": usage_meta}
        raise RuntimeError("Gemini API request failed after retries")

    async def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        usage: Optional[TokenUsageAccumulator] = None,
        temperature: float = 0.1,
        images: Optional[List[str]] = None,
        model: Optional[str] = None,
        thinking_level: str = "low",
        max_images: int = 3,
        on_thought: Optional[Callable[[str], None]] = None,
        stream: bool = False,
    ) -> Dict[str, Any]:
        """Request a structured JSON object response from Gemini.

        `model` overrides the client's default model for this call (e.g. the small
        guard model), and `thinking_level` sets the reasoning effort ("low"/"high").
        With `on_thought`, Gemini also returns short summaries of its thinking; each is
        passed to on_thought and kept out of the JSON.
        """
        parts: List[Dict[str, Any]] = [{"text": user_prompt}]
        for img in (images or [])[:max_images]:
            img_part = await _image_to_gemini_part(img, transport=self._transport)
            if img_part is not None:
                parts.append(img_part)

        payload: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingLevel": thinking_level, **({"includeThoughts": True} if on_thought else {})},
            },
        }
        # One retry if the model returns empty or malformed JSON (rare, but it kills a whole analysis).
        for attempt in range(2):
            if stream and on_thought is not None:
                # Thoughts were already passed on live; don't send them again below.
                data, on_thought_after = await self._post_stream(payload, model, on_thought), None
            else:
                data, on_thought_after = await self._post(payload, model=model), on_thought
            if usage is not None:
                usage.add(data.get("usageMetadata"))
            candidates = data.get("candidates") or []
            try:
                if not candidates:
                    raise ValueError(f"Gemini returned no candidates: {str(data)[:300]}")
                resp_parts = (candidates[0].get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in resp_parts
                               if isinstance(p, dict) and "text" in p and not p.get("thought"))
                result = extract_json_object(text)
                if on_thought_after is not None:
                    for p in resp_parts:
                        if isinstance(p, dict) and p.get("thought") and str(p.get("text") or "").strip():
                            on_thought(str(p["text"]).strip())
                return result
            except ValueError as exc:  # json.JSONDecodeError is a ValueError
                if attempt == 1:
                    raise RuntimeError(f"Gemini returned invalid JSON twice: {exc}") from exc
                logger.warning("Gemini returned invalid JSON (%s); retrying once.", exc)
        raise RuntimeError("unreachable")

    async def generate_json_with_google_search(
        self,
        system_prompt: str,
        user_prompt: str,
        usage: Optional[TokenUsageAccumulator] = None,
        temperature: float = 0.0,
    ) -> Tuple[Dict[str, Any], List[Dict[str, str]]]:
        """Request a Google-Search-grounded JSON response from Gemini.

        Returns:
            (parsed_json_dict, grounded_web_sources[{title, url}])
        """
        payload: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {
                "temperature": temperature,
                "thinkingConfig": {"thinkingLevel": "low"},
            },
        }
        data = await self._post(payload)
        if usage is not None:
            usage.add(data.get("usageMetadata"))
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini returned no candidates: {data}")
        cand = candidates[0]
        resp_parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in resp_parts if isinstance(p, dict) and "text" in p)

        sources: List[Dict[str, str]] = []
        gm = cand.get("groundingMetadata") or {}
        for chunk in gm.get("groundingChunks") or []:
            web = chunk.get("web") if isinstance(chunk, dict) else None
            if isinstance(web, dict) and web.get("uri"):
                sources.append(
                    {
                        "title": str(web.get("title") or "Retail Reference"),
                        "url": str(web["uri"]),
                    }
                )
        return extract_json_object(text), sources[:3]

    async def search_text(
        self,
        system_prompt: str,
        user_prompt: str,
        usage: Optional[TokenUsageAccumulator] = None,
        model: Optional[str] = None,
    ) -> Tuple[str, List[Dict[str, str]]]:
        """Google-Search-grounded plain-text answer plus its web sources [{title, url}]."""
        payload: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.0, "thinkingConfig": {"thinkingLevel": "low"}},
        }
        data = await self._post(payload, model=model)
        if usage is not None:
            usage.add(data.get("usageMetadata"))
        cand = (data.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        sources: List[Dict[str, str]] = []
        for chunk in (cand.get("groundingMetadata") or {}).get("groundingChunks") or []:
            web = chunk.get("web") if isinstance(chunk, dict) else None
            if isinstance(web, dict) and web.get("uri"):
                sources.append({"title": str(web.get("title") or ""), "url": str(web["uri"])})
        return text, sources

    async def generate_turn_with_tools(
        self,
        system_prompt: str,
        contents: List[Dict[str, Any]],
        function_declarations: List[Dict[str, Any]],
        usage: Optional[TokenUsageAccumulator] = None,
        temperature: float = 0.1,
        on_thought: Optional[Callable[[str], None]] = None,
    ) -> Tuple[List[Dict[str, Any]], str, Dict[str, Any]]:
        """Execute one turn of a Gemini function-calling conversation.

        With on_thought, Gemini also returns short summaries of its thinking; each is passed to
        on_thought and kept out of the returned text."""
        thinking: Dict[str, Any] = {"thinkingLevel": "low"}
        if on_thought is not None:
            thinking["includeThoughts"] = True
        payload: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "tools": [{"functionDeclarations": function_declarations}],
            "generationConfig": {
                "temperature": temperature,
                "thinkingConfig": thinking,
            },
        }
        data = await self._post(payload)
        if usage is not None:
            usage.add(data.get("usageMetadata"))
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini returned no candidates: {data}")
        model_content = candidates[0].get("content") or {"role": "model", "parts": []}
        parts = model_content.get("parts") or []
        function_calls: List[Dict[str, Any]] = []
        text_chunks: List[str] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if "functionCall" in part:
                function_calls.append(part["functionCall"])
            elif part.get("thought"):
                if on_thought is not None and str(part.get("text") or "").strip():
                    on_thought(str(part["text"]).strip())
            elif "text" in part:
                text_chunks.append(part["text"])
        return function_calls, "".join(text_chunks).strip(), model_content
