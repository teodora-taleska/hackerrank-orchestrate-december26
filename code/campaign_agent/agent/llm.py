"""Provider-neutral chat session with tool calling, plus a replay cache.

Two adapters:
- AnthropicSession: the official Anthropic SDK (default; claude-opus-5-5). Adaptive thinking with an
  explicit effort level, prompt caching, and the server-side refusal fallback.
- OpenAICompatibleSession: any OpenAI-compatible Chat Completions endpoint (OpenAI, xAI, a local
  Ollama server). Selected with LLM_PROVIDER=openai_compatible and LLM_BASE_URL.

Sampling parameters (temperature, top_p, top_k) are not sent: current Claude models reject them.
Reproducibility comes from the response cache: identical requests replay identical responses.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable

from ..cache.disk_cache import DiskCache, cache_key

# Models that accept the server-side refusal fallback (claude-api skill, model table).
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-fable-5-2", "claude-fable-5-1", "claude-sonnet-5-5"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class FatalLLMError(RuntimeError):
    """Configuration or credential problems: stop the whole run instead of failing every case."""


class RefusalError(RuntimeError):
    pass


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    strict: bool = False


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class TurnResult:
    text: str
    tool_calls: list[ToolCall]
    stop_reason: str
    usage: dict[str, int]
    model: str
    cache_hit: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


class ChatSession:
    """One conversation. Subclasses keep the message list in their provider's own format."""

    provider = "base"

    def __init__(self, model: str, system: str, tools: list[ToolSpec], cache: DiskCache | None, effort: str) -> None:
        self.model = model
        self.system = system
        self.tools = tools
        self.cache = cache
        self.effort = effort

    # -- conversation building -----------------------------------------------------------------
    def add_user_text(self, text: str) -> None:
        raise NotImplementedError

    def add_tool_results(self, results: list[tuple[str, str, bool]]) -> None:
        """results: (tool_call_id, content, is_error)."""
        raise NotImplementedError

    def add_operator_note(self, text: str) -> None:
        """An instruction from our own code (never from data), e.g. validation feedback."""
        raise NotImplementedError

    # -- calling ---------------------------------------------------------------------------------
    def _request_payload(self) -> dict[str, Any]:
        raise NotImplementedError

    def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def _parse(self, raw: dict[str, Any]) -> TurnResult:
        raise NotImplementedError

    def _append_assistant(self, raw: dict[str, Any]) -> None:
        raise NotImplementedError

    def step(self) -> TurnResult:
        payload = self._request_payload()
        key = cache_key({"provider": self.provider, "payload": payload})
        raw = self.cache.get(key) if self.cache else None
        hit = raw is not None
        if raw is None:
            raw = self._call(payload)
            if self.cache:
                self.cache.put(key, raw)
        self._append_assistant(raw)
        result = self._parse(raw)
        result.cache_hit = hit
        return result


# ---------------------------------------------------------------------------------------------
# Anthropic
# ---------------------------------------------------------------------------------------------


class AnthropicSession(ChatSession):
    provider = "anthropic"
    max_tokens = 16000

    def __init__(self, client, model, system, tools, cache, effort) -> None:
        super().__init__(model, system, tools, cache, effort)
        self.client = client
        self.messages: list[dict[str, Any]] = []

    def add_user_text(self, text: str) -> None:
        self.messages.append({"role": "user", "content": [{"type": "text", "text": text}]})

    def add_tool_results(self, results: list[tuple[str, str, bool]]) -> None:
        blocks = [
            {"type": "tool_result", "tool_use_id": tid, "content": content, **({"is_error": True} if err else {})}
            for tid, content, err in results
        ]
        self.messages.append({"role": "user", "content": blocks})

    def add_operator_note(self, text: str) -> None:
        # Mid-conversation system message: carries operator authority and keeps the cached prefix.
        # It must follow a user message, so it is always sent right after tool results or user text.
        if not self.messages or self.messages[-1]["role"] != "user":
            self.messages.append({"role": "user", "content": [{"type": "text", "text": "(continue)"}]})
        self.messages.append({"role": "system", "content": text})

    def _tool_defs(self) -> list[dict[str, Any]]:
        defs = []
        for t in self.tools:
            d = {"name": t.name, "description": t.description, "input_schema": t.input_schema}
            if t.strict:
                d["strict"] = True
            defs.append(d)
        return defs

    def _request_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": [{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}],
            "tools": self._tool_defs(),
            "messages": self.messages,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self.effort},
            # Automatic caching of the growing conversation prefix.
            "cache_control": {"type": "ephemeral"},
        }
        if self.model in FALLBACK_MODELS:
            payload["betas"] = [FALLBACK_BETA]
            payload["fallbacks"] = "default"
        return payload

    def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        import anthropic

        try:
            if "betas" in payload:
                response = self.client.beta.messages.create(**payload)
            else:
                response = self.client.messages.create(**payload)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.NotFoundError) as exc:
            raise FatalLLMError(f"{type(exc).__name__}: {getattr(exc, 'message', exc)}") from exc
        except anthropic.BadRequestError as exc:
            raise FatalLLMError(f"bad request (check model and parameters): {getattr(exc, 'message', exc)}") from exc
        raw = response.model_dump(mode="json", exclude_none=True)
        raw["_request_id"] = getattr(response, "_request_id", None)
        return raw

    def _append_assistant(self, raw: dict[str, Any]) -> None:
        # Content goes back unchanged (thinking blocks and fallback blocks included).
        self.messages.append({"role": "assistant", "content": raw.get("content", [])})

    def _parse(self, raw: dict[str, Any]) -> TurnResult:
        if raw.get("stop_reason") == "refusal":
            details = raw.get("stop_details") or {}
            raise RefusalError(f"model declined (category={details.get('category')})")
        text = "".join(b.get("text", "") for b in raw.get("content", []) if b.get("type") == "text")
        calls = [
            ToolCall(b["id"], b["name"], b.get("input") or {})
            for b in raw.get("content", [])
            if b.get("type") == "tool_use"
        ]
        u = raw.get("usage") or {}
        usage = {
            "input_tokens": int(u.get("input_tokens") or 0),
            "output_tokens": int(u.get("output_tokens") or 0),
            "cache_read_input_tokens": int(u.get("cache_read_input_tokens") or 0),
            "cache_creation_input_tokens": int(u.get("cache_creation_input_tokens") or 0),
        }
        fallback = [b for b in raw.get("content", []) if b.get("type") == "fallback"]
        return TurnResult(
            text=text,
            tool_calls=calls,
            stop_reason=raw.get("stop_reason", ""),
            usage=usage,
            model=raw.get("model", self.model),
            extra={"request_id": raw.get("_request_id"), "fallback_blocks": fallback} if fallback else {"request_id": raw.get("_request_id")},
        )


# ---------------------------------------------------------------------------------------------
# OpenAI-compatible (OpenAI, xAI, Ollama, ...)
# ---------------------------------------------------------------------------------------------


class OpenAICompatibleSession(ChatSession):
    provider = "openai_compatible"

    def __init__(self, client, model, system, tools, cache, effort) -> None:
        super().__init__(model, system, tools, cache, effort)
        self.client = client
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": system}]

    def add_user_text(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def add_tool_results(self, results: list[tuple[str, str, bool]]) -> None:
        for tid, content, err in results:
            self.messages.append({"role": "tool", "tool_call_id": tid, "content": ("ERROR: " if err else "") + content})

    def add_operator_note(self, text: str) -> None:
        self.messages.append({"role": "system", "content": text})

    def _request_payload(self) -> dict[str, Any]:
        payload = {
            "model": self.model,
            "messages": self.messages,
            "tools": [
                {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.input_schema}}
                for t in self.tools
            ],
            "tool_choice": "auto",
        }
        if os.environ.get("LLM_REASONING_EFFORT"):
            payload["reasoning_effort"] = os.environ["LLM_REASONING_EFFORT"]
        return payload

    def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        import openai

        try:
            response = self.client.chat.completions.create(**payload)
        except (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError) as exc:
            raise FatalLLMError(f"{type(exc).__name__}: {exc}") from exc
        except openai.BadRequestError as exc:
            raise FatalLLMError(f"bad request: {exc}") from exc
        return response.model_dump(mode="json", exclude_none=True)

    def _append_assistant(self, raw: dict[str, Any]) -> None:
        msg = (raw.get("choices") or [{}])[0].get("message", {})
        out: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("tool_calls"):
            out["tool_calls"] = msg["tool_calls"]
        self.messages.append(out)

    def _parse(self, raw: dict[str, Any]) -> TurnResult:
        import json

        choice = (raw.get("choices") or [{}])[0]
        msg = choice.get("message", {})
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function", {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {"_invalid_json": fn.get("arguments")}
            calls.append(ToolCall(tc.get("id", ""), fn.get("name", ""), args if isinstance(args, dict) else {"_value": args}))
        u = raw.get("usage") or {}
        cached = int(((u.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0)
        usage = {
            "input_tokens": int(u.get("prompt_tokens") or 0) - cached,
            "output_tokens": int(u.get("completion_tokens") or 0),
            "cache_read_input_tokens": cached,
            "cache_creation_input_tokens": 0,
        }
        return TurnResult(
            text=msg.get("content") or "",
            tool_calls=calls,
            stop_reason=choice.get("finish_reason", ""),
            usage=usage,
            model=raw.get("model", self.model),
        )


# ---------------------------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------------------------

SessionFactory = Callable[[str, list[ToolSpec], str], ChatSession]


def make_session_factory(settings, cache: DiskCache | None) -> SessionFactory:
    """Returns factory(system_prompt, tools, effort) -> ChatSession for the configured provider."""
    provider = settings.llm_provider
    if provider == "anthropic":
        import anthropic

        client = anthropic.Anthropic(max_retries=4, timeout=600.0)  # credentials from env or `ant auth login`

        def factory(system: str, tools: list[ToolSpec], effort: str) -> ChatSession:
            return AnthropicSession(client, settings.llm_model, system, tools, cache, effort)

        return factory
    if provider == "openai_compatible":
        import openai

        base_url = settings.llm_base_url
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            if base_url and ("localhost" in base_url or "127.0.0.1" in base_url):
                api_key = "local"  # local servers such as Ollama ignore the key
            else:
                raise FatalLLMError("OPENAI_API_KEY is not set for the openai_compatible provider")
        client = openai.OpenAI(base_url=base_url, api_key=api_key, max_retries=4, timeout=600.0)

        def factory(system: str, tools: list[ToolSpec], effort: str) -> ChatSession:
            return OpenAICompatibleSession(client, settings.llm_model, system, tools, cache, effort)

        return factory
    raise FatalLLMError(f"unknown LLM_PROVIDER {provider!r} (use anthropic or openai_compatible)")


# ---------------------------------------------------------------------------------------------
# Vision: one-shot description of labelled frames (used by inspect_creative)
# ---------------------------------------------------------------------------------------------


@dataclass
class VisionResult:
    text: str
    usage: dict[str, int]
    model: str
    provider: str
    cache_hit: bool


class VisionClient:
    provider = "base"

    def __init__(self, model: str, cache: DiskCache | None, effort: str) -> None:
        self.model = model
        self.cache = cache
        self.effort = effort

    def _call(self, system: str, frames: list[tuple[str, bytes]], prompt: str) -> dict[str, Any]:
        raise NotImplementedError

    def describe(self, system: str, frames: list[tuple[str, bytes]], prompt: str) -> VisionResult:
        """frames: (label, jpeg bytes). Cached by model, prompts and frame content hashes."""
        import hashlib

        key = cache_key({
            "provider": self.provider, "model": self.model, "effort": self.effort, "system": system, "prompt": prompt,
            "frames": [(label, hashlib.sha256(data).hexdigest()) for label, data in frames],
        })
        raw = self.cache.get(key) if self.cache else None
        hit = raw is not None
        if raw is None:
            raw = self._call(system, frames, prompt)
            if self.cache:
                self.cache.put(key, raw)
        return VisionResult(raw["text"], raw["usage"], raw.get("model", self.model), self.provider, hit)


class AnthropicVision(VisionClient):
    provider = "anthropic"

    def __init__(self, client, model, cache, effort) -> None:
        super().__init__(model, cache, effort)
        self.client = client

    def _call(self, system, frames, prompt):
        import base64

        import anthropic

        content: list[dict[str, Any]] = []
        for label, data in frames:
            content.append({"type": "text", "text": f"Frame {label}:"})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.standard_b64encode(data).decode("ascii")}})
        content.append({"type": "text", "text": prompt})
        kwargs: dict[str, Any] = {
            "model": self.model, "max_tokens": 8000, "system": system,
            "messages": [{"role": "user", "content": content}],
            "thinking": {"type": "adaptive"}, "output_config": {"effort": self.effort},
        }
        try:
            if self.model in FALLBACK_MODELS:
                response = self.client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
            else:
                response = self.client.messages.create(**kwargs)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.NotFoundError, anthropic.BadRequestError) as exc:
            raise FatalLLMError(f"vision call failed: {type(exc).__name__}: {getattr(exc, 'message', exc)}") from exc
        if response.stop_reason == "refusal":
            raise RefusalError("vision model declined")
        u = response.usage
        return {
            "text": "".join(b.text for b in response.content if b.type == "text"),
            "model": response.model,
            "usage": {
                "input_tokens": int(u.input_tokens or 0), "output_tokens": int(u.output_tokens or 0),
                "cache_read_input_tokens": int(getattr(u, "cache_read_input_tokens", 0) or 0),
                "cache_creation_input_tokens": int(getattr(u, "cache_creation_input_tokens", 0) or 0),
            },
        }


class OpenAICompatibleVision(VisionClient):
    provider = "openai_compatible"

    def __init__(self, client, model, cache, effort) -> None:
        super().__init__(model, cache, effort)
        self.client = client

    def _call(self, system, frames, prompt):
        import base64

        import openai

        parts: list[dict[str, Any]] = []
        for label, data in frames:
            parts.append({"type": "text", "text": f"Frame {label}:"})
            parts.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.standard_b64encode(data).decode("ascii")}})
        parts.append({"type": "text", "text": prompt})
        try:
            response = self.client.chat.completions.create(
                model=self.model, messages=[{"role": "system", "content": system}, {"role": "user", "content": parts}]
            )
        except (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError) as exc:
            raise FatalLLMError(f"vision call failed: {type(exc).__name__}: {exc}") from exc
        u = response.usage
        return {
            "text": response.choices[0].message.content or "",
            "model": response.model,
            "usage": {"input_tokens": int(getattr(u, "prompt_tokens", 0) or 0), "output_tokens": int(getattr(u, "completion_tokens", 0) or 0),
                      "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        }


def make_vision_client(settings, cache: DiskCache | None) -> VisionClient:
    model = settings.vision_model or settings.llm_model
    if settings.llm_provider == "anthropic":
        import anthropic

        return AnthropicVision(anthropic.Anthropic(max_retries=4, timeout=600.0), model, cache, settings.vision_effort)
    if settings.llm_provider == "openai_compatible":
        import openai

        base_url = settings.llm_base_url
        api_key = os.environ.get("OPENAI_API_KEY") or ("local" if base_url and ("localhost" in base_url or "127.0.0.1" in base_url) else None)
        if not api_key:
            raise FatalLLMError("OPENAI_API_KEY is not set for the openai_compatible provider")
        return OpenAICompatibleVision(openai.OpenAI(base_url=base_url, api_key=api_key, max_retries=4, timeout=600.0), model, cache, settings.vision_effort)
    raise FatalLLMError(f"unknown LLM_PROVIDER {settings.llm_provider!r}")
