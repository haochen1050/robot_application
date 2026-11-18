"""Minimal client for an external Ollama server. The application never starts or stops Ollama."""

from __future__ import annotations

import json
import re
from typing import Any, Optional

import httpx


class OllamaError(RuntimeError):
    pass


_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


class OllamaClient:
    def __init__(self, base_url: str = "http://localhost:11434", model: str = "qwen3:8b", timeout_s: float = 60.0,
                 transport: Optional[httpx.BaseTransport] = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._http = httpx.Client(base_url=self.base_url, timeout=timeout_s, transport=transport)

    def available_models(self) -> list[str]:
        try:
            response = self._http.get("/api/tags", timeout=5.0)
            response.raise_for_status()
        except httpx.HTTPError as e:
            raise OllamaError(f"Ollama is not reachable at {self.base_url}: {e}") from e
        return [m["name"] for m in response.json().get("models", [])]

    def check(self) -> None:
        """Raise OllamaError if the server is down or the model is not pulled."""
        models = self.available_models()
        if self.model not in models and f"{self.model}:latest" not in models:
            raise OllamaError(
                f"Ollama at {self.base_url} does not have the model '{self.model}' "
                f"(has: {', '.join(models) or 'none'}). Run: ollama pull {self.model}"
            )

    def chat_json(self, system: str, user: str, schema: dict[str, Any]) -> dict[str, Any]:
        """One non-streaming chat turn whose answer must be a JSON object matching ``schema``."""
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False,
            "think": False,  # Qwen3 reasons by default; the answer is a small JSON object
            "format": schema,
            "options": {"temperature": 0},
        }
        try:
            response = self._http.post("/api/chat", json=payload)
            response.raise_for_status()
            content = response.json()["message"]["content"]
        except httpx.HTTPStatusError as e:
            raise OllamaError(f"Ollama returned {e.response.status_code}: {e.response.text[:300]}") from e
        except httpx.HTTPError as e:
            raise OllamaError(f"Ollama request failed at {self.base_url}: {e}") from e
        except (KeyError, ValueError) as e:
            raise OllamaError(f"Unexpected Ollama response: {e}") from e
        content = _THINK.sub("", content).strip()
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as e:
            raise OllamaError(f"Model output is not JSON: {content[:300]!r}") from e
        if not isinstance(parsed, dict):
            raise OllamaError(f"Model output is not a JSON object: {content[:300]!r}")
        return parsed

    def close(self) -> None:
        self._http.close()
