"""LLM provider abstraction with tool calling.

The transcript is kept in a provider-neutral form:

    {"role": "user", "content": str}
    {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "input"}]}
    {"role": "tool", "tool_call_id": str, "name": str, "content": str}

``AnthropicProvider`` and ``OpenAIProvider`` call the HTTP APIs directly (httpx). The offline
provider lives in ``offline.py`` and implements the same ``step`` interface deterministically.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import httpx

from rcp.config import Settings


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ProviderResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)


class LLMProvider(ABC):
    name: str

    @abstractmethod
    def step(
        self, system: str, transcript: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> ProviderResponse:
        """Return the next assistant turn (text and/or tool calls)."""


class AnthropicProvider(LLMProvider):
    name = "anthropic"
    URL = "https://api.anthropic.com/v1/messages"

    def __init__(self, settings: Settings) -> None:
        if settings.anthropic_api_key is None:
            raise ValueError("RCP_ANTHROPIC_API_KEY is required for the anthropic provider")
        self.key = settings.anthropic_api_key.get_secret_value()
        self.model = settings.llm_model
        self.client = httpx.Client(timeout=120)

    def _messages(self, transcript: list[dict[str, Any]]) -> list[dict[str, Any]]:
        msgs: list[dict[str, Any]] = []
        for m in transcript:
            if m["role"] == "user":
                msgs.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                blocks: list[dict[str, Any]] = (
                    [{"type": "text", "text": m["content"]}] if m.get("content") else []
                )
                blocks += [
                    {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["input"]}
                    for c in m.get("tool_calls", [])
                ]
                msgs.append({"role": "assistant", "content": blocks})
            elif m["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                if msgs and msgs[-1]["role"] == "user" and isinstance(msgs[-1]["content"], list):
                    msgs[-1]["content"].append(block)
                else:
                    msgs.append({"role": "user", "content": [block]})
        return msgs

    def step(self, system, transcript, tools):
        body = {
            "model": self.model,
            "max_tokens": 4096,
            "system": system,
            "messages": self._messages(transcript),
            "tools": tools,
        }
        r = self.client.post(
            self.URL, json=body, headers={"x-api-key": self.key, "anthropic-version": "2023-06-01"}
        )
        r.raise_for_status()
        data = r.json()
        out = ProviderResponse(usage=data.get("usage", {}))
        for block in data["content"]:
            if block["type"] == "text":
                out.text += block["text"]
            elif block["type"] == "tool_use":
                out.tool_calls.append(ToolCall(block["id"], block["name"], block["input"]))
        return out


class OpenAIProvider(LLMProvider):
    name = "openai"

    def __init__(self, settings: Settings) -> None:
        if settings.openai_api_key is None:
            raise ValueError("RCP_OPENAI_API_KEY is required for the openai provider")
        self.key = settings.openai_api_key.get_secret_value()
        self.model = settings.llm_model
        self.url = settings.openai_base_url.rstrip("/") + "/chat/completions"
        self.client = httpx.Client(timeout=120)

    def step(self, system, transcript, tools):
        msgs: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for m in transcript:
            if m["role"] == "assistant":
                msgs.append(
                    {
                        "role": "assistant",
                        "content": m.get("content") or None,
                        "tool_calls": [
                            {
                                "id": c["id"],
                                "type": "function",
                                "function": {"name": c["name"], "arguments": json.dumps(c["input"])},
                            }
                            for c in m.get("tool_calls", [])
                        ]
                        or None,
                    }
                )
            elif m["role"] == "tool":
                msgs.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
            else:
                msgs.append({"role": "user", "content": m["content"]})
        fns = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["input_schema"],
                },
            }
            for t in tools
        ]
        r = self.client.post(
            self.url,
            json={"model": self.model, "messages": msgs, "tools": fns},
            headers={"Authorization": f"Bearer {self.key}"},
        )
        r.raise_for_status()
        data = r.json()
        choice = data["choices"][0]["message"]
        out = ProviderResponse(text=choice.get("content") or "", usage=data.get("usage", {}))
        for c in choice.get("tool_calls") or []:
            out.tool_calls.append(
                ToolCall(c["id"], c["function"]["name"], json.loads(c["function"]["arguments"] or "{}"))
            )
        return out
