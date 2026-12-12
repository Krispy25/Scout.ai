"""Tiny client for a local Ollama server (https://ollama.com).

Used for embeddings (pass 1, optional) and the deep score (pass 2).
Everything stays on your computer.
"""

from __future__ import annotations

import json
import logging

import httpx

log = logging.getLogger(__name__)


class Ollama:
    def __init__(self, url: str = "http://localhost:11434", client: httpx.Client | None = None):
        self.url = url.rstrip("/")
        self.client = client or httpx.Client(timeout=180)

    def available(self) -> bool:
        try:
            return self.client.get(f"{self.url}/api/tags", timeout=3).status_code == 200
        except httpx.HTTPError:
            return False

    def has_model(self, model: str) -> bool:
        try:
            tags = self.client.get(f"{self.url}/api/tags", timeout=3).json()
        except (httpx.HTTPError, ValueError):
            return False
        names = {m.get("name", "") for m in tags.get("models", [])}
        return model in names or f"{model}:latest" in names or any(
            n.split(":")[0] == model for n in names
        )

    def embed(self, model: str, texts: list[str]) -> list[list[float]]:
        r = self.client.post(f"{self.url}/api/embed", json={"model": model, "input": texts})
        r.raise_for_status()
        return r.json()["embeddings"]

    def chat_json(self, model: str, system: str, user: str) -> dict:
        """Ask the model for a JSON object. Raises ValueError if it doesn't return one."""
        r = self.client.post(
            f"{self.url}/api/chat",
            json={
                "model": model,
                "stream": False,
                "format": "json",
                "options": {"temperature": 0, "num_ctx": 8192},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            },
        )
        r.raise_for_status()
        content = r.json()["message"]["content"]
        try:
            return json.loads(content)
        except json.JSONDecodeError as e:
            raise ValueError(f"model did not return JSON: {content[:200]!r}") from e

    def chat_stream(self, model: str, messages: list[dict], temperature: float = 0.2):
        """Like chat(), but yields the JSON text piece by piece as the model writes it."""
        with self.client.stream(
            "POST", f"{self.url}/api/chat",
            json={"model": model, "stream": True, "format": "json", "keep_alive": "30m",
                  "options": {"temperature": temperature, "num_ctx": 8192}, "messages": messages},
            timeout=150,
        ) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if not line.strip():
                    continue
                part = json.loads(line)
                if part.get("error"):
                    raise ValueError(f"model error: {part['error']}")
                piece = (part.get("message") or {}).get("content") or ""
                if piece:
                    yield piece
                if part.get("done"):
                    break

    def chat(self, model: str, messages: list[dict], temperature: float = 0.2) -> dict:
        """A multi-turn chat that must answer with a JSON object (the assistant)."""
        r = self.client.post(
            f"{self.url}/api/chat",
            json={"model": model, "stream": False, "format": "json", "keep_alive": "30m",
                  "options": {"temperature": temperature, "num_ctx": 8192}, "messages": messages},
            timeout=150,
        )
        r.raise_for_status()
        content = r.json()["message"]["content"]
        try:
            out = json.loads(content)
        except json.JSONDecodeError as e:
            raise ValueError(f"model did not return JSON: {content[:200]!r}") from e
        if not isinstance(out, dict):
            raise ValueError("model did not return a JSON object")
        return out
