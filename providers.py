#!/usr/bin/env python3
"""
Provider abstraction for open-agent.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Supports:
  - OpenAI-compatible endpoints (llama.cpp, vLLM, LiteLLM, OpenAI, OpenRouter, Groq, etc.)
  - Ollama native API (for Ollama < 0.3.0 without /v1/chat/completions)
  - Anthropic (Claude)

Configuration via environment variables:
  LLM_PROVIDER    - "openai" (default), "ollama", "anthropic", "openrouter"
  LLM_BASE        - Base URL for the API (default: http://localhost:8083/v1)
  LLM_API_KEY     - API key (for OpenAI, OpenRouter, Anthropic)
  LLM_MODEL       - Model name override (default: auto-detected)
  LLM_MAX_TOKENS  - Max generation tokens (default: 4096)
  LLM_TEMPERATURE - Temperature (default: 0.6)
"""

import json
import os
import time
import httpx
from typing import Any

# ── Configuration ───────────────────────────────────────────────────────────────

PROVIDER = os.environ.get("LLM_PROVIDER", "openai").lower().strip()
BASE_URL = os.environ.get("LLM_BASE", "http://localhost:8083/v1").rstrip("/")
API_KEY = os.environ.get("LLM_API_KEY", "")
MODEL = os.environ.get("LLM_MODEL", "")
MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "4096"))
TEMPERATURE = float(os.environ.get("LLM_TEMPERATURE", "0.6"))
LLM_RETRIES = max(0, int(os.environ.get("LLM_RETRIES", "2")))

# Reasoning effort is a provider-native request option, not a prompt trick.
# ``off`` must still be sent to local templates (Qwen3 defaults to thinking).
THINKING_LEVELS = ("off", "low", "medium", "high", "max")
_THINKING_ALIASES = {
    "none": "off",
    "false": "off",
    "0": "off",
    "on": "medium",
    "true": "medium",
    "1": "medium",
    "med": "medium",
    "mid": "medium",
    "minimum": "low",
    "maximum": "max",
}
_THINKING_BUDGETS = {"low": 1024, "medium": 4096, "high": 8192, "max": 16384}
THINKING = os.environ.get("LLM_THINKING", "").strip().lower()

# Auto-detect provider from base URL if not explicitly set
if PROVIDER == "openai" and not API_KEY:
    # Check if it looks like a known provider
    if "openrouter" in BASE_URL.lower():
        PROVIDER_ACTUAL = "openrouter"
    elif "api.openai.com" in BASE_URL.lower():
        PROVIDER_ACTUAL = "openai"
    elif "api.groq.com" in BASE_URL.lower():
        PROVIDER_ACTUAL = "groq"
    elif "ollama" in BASE_URL.lower() or "11434" in BASE_URL:
        PROVIDER_ACTUAL = "ollama"
    elif "8083" in BASE_URL or "127.0.0.1" in BASE_URL or "localhost" in BASE_URL:
        PROVIDER_ACTUAL = "llamacpp"
    else:
        PROVIDER_ACTUAL = "openai"  # assume local llama.cpp/vLLM
else:
    PROVIDER_ACTUAL = PROVIDER

# Provider-specific model defaults
PROVIDER_DEFAULTS = {
    "openai": MODEL or "gpt-4o-mini",
    "openrouter": MODEL or "openrouter/auto",
    "ollama": MODEL or "llama3.2",
    "anthropic": MODEL or "claude-sonnet-4",
    "groq": MODEL or "llama-3.3-70b-versatile",
    "llamacpp": MODEL or "local",
}


class ProviderError(RuntimeError):
    """A user-facing failure from the configured LLM backend."""

    def __init__(self, message: str, *, status_code: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


def canonical_usage(usage: dict | None) -> dict:
    """Return server-reported token counts under the OpenAI-compatible keys.

    This deliberately does *not* estimate tokens.  The terminal meter is an
    accounting display, so a missing provider count must remain missing rather
    than being replaced by a character-count guess.  Providers use different
    field names for the same measurement:

    * OpenAI-compatible: ``prompt_tokens`` / ``completion_tokens``
    * Anthropic: ``input_tokens`` / ``output_tokens``
    * native Ollama: ``prompt_eval_count`` / ``eval_count``
    """
    result = dict(usage or {})

    def _count(*names: str) -> int | None:
        for name in names:
            value = result.get(name)
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                return max(0, int(value))
        return None

    prompt = _count("prompt_tokens", "input_tokens", "prompt_eval_count")
    completion = _count("completion_tokens", "output_tokens", "eval_count")
    if prompt is not None:
        result["prompt_tokens"] = prompt
    if completion is not None:
        result["completion_tokens"] = completion
    return result


def get_chat_url() -> str:
    """Get the chat completions URL for the current provider."""
    if PROVIDER_ACTUAL == "anthropic":
        return "https://api.anthropic.com/v1/messages"
    elif PROVIDER_ACTUAL == "ollama" and not BASE_URL.endswith("/v1"):
        # Ollama native API
        return BASE_URL.rstrip("/") + "/api/chat"
    return BASE_URL + "/chat/completions"


def get_headers() -> dict:
    """Get HTTP headers for the current provider."""
    headers = {"User-Agent": "open-agent/2.2"}
    if PROVIDER_ACTUAL == "openai":
        if API_KEY:
            headers["Authorization"] = f"Bearer {API_KEY}"
    elif PROVIDER_ACTUAL == "openrouter":
        headers["Authorization"] = f"Bearer {API_KEY or os.environ.get('OPENROUTER_API_KEY', '')}"
        headers["HTTP-Referer"] = os.environ.get("OPENROUTER_REFERER", "https://github.com/oppenheimer-rick/open-agent")
    elif PROVIDER_ACTUAL == "anthropic":
        headers["x-api-key"] = API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
        headers["anthropic-version"] = "2023-06-01"
        headers["Content-Type"] = "application/json"
    elif PROVIDER_ACTUAL == "groq":
        headers["Authorization"] = f"Bearer {API_KEY or os.environ.get('GROQ_API_KEY', '')}"
    return headers


def _normalize_messages_for_template(messages: list) -> list:
    """Normalize OpenAI messages for strict Jinja templates (e.g. Qwen3).

    llama.cpp's Qwen3 template with ``--jinja`` raises if a ``system`` message
    appears anywhere except the very first position:

        raise_exception('System message must be at the beginning')

    The agentic loop historically injects multiple ``system`` messages
    (grounding, memory, workspace updates, loop guards) after the
    conversation has started.  Merge all leading ``system`` messages into a
    single first entry and demote any later ``system`` notices to ``user``
    with an explicit prefix so they survive transport without triggering the
    template.
    """
    if not messages:
        return messages
    out: list[dict] = []
    leading_system_done = False
    for m in messages:
        role = m.get("role")
        if role == "system":
            content = m.get("content") or ""
            if not content.strip():
                continue
            # Still in the leading header? (only system messages seen so far)
            if not leading_system_done and all(x.get("role") == "system" for x in out):
                if out and out[0].get("role") == "system":
                    existing = out[0]["content"]
                    if content not in existing:
                        out[0]["content"] = existing.rstrip() + "\n\n---\n\n" + content
                else:
                    out.append({"role": "system", "content": content})
                continue
            # System injected mid-conversation → demote to user
            leading_system_done = True
            out.append({"role": "user", "content": f"[SYSTEM NOTICE]\n{content}"})
            continue
        # Any non-system role ends the leading window
        if out and out[0].get("role") == "system":
            leading_system_done = True
        # Preserve the message as-is (tool/assistant/user)
        out.append(dict(m))
    return out


def get_model() -> str:
    """Return the effective model name."""
    return MODEL or PROVIDER_DEFAULTS.get(PROVIDER_ACTUAL, "local")


def get_temperature() -> float:
    return TEMPERATURE


def get_max_tokens() -> int:
    return MAX_TOKENS


def get_retries() -> int:
    return LLM_RETRIES


def normalize_thinking(level: str | None) -> str:
    """Normalize a user-facing reasoning level, accepting ``med`` and aliases."""
    raw = (level or "").strip().lower()
    if not raw:
        return ""
    raw = _THINKING_ALIASES.get(raw, raw)
    if raw not in THINKING_LEVELS:
        choices = " | ".join(THINKING_LEVELS)
        raise ValueError(f"Invalid reasoning level '{level}'. Choose: {choices}")
    return raw


def get_thinking() -> str:
    """Return the active reasoning level, or ``""`` for provider default."""
    raw = os.environ.get("LLM_THINKING", THINKING).strip().lower()
    try:
        return normalize_thinking(raw)
    except ValueError:
        return ""


def set_thinking(level: str | None) -> str:
    """Set reasoning for subsequent requests and return the normalized value."""
    global THINKING
    normalized = normalize_thinking(level)
    THINKING = normalized
    if normalized:
        os.environ["LLM_THINKING"] = normalized
    else:
        os.environ.pop("LLM_THINKING", None)
    return normalized


def thinking_status(provider: str | None = None, level: str | None = None) -> str:
    """Describe how the current level maps to the provider's native option."""
    level = get_thinking() if level is None else normalize_thinking(level)
    provider = (provider or PROVIDER_ACTUAL).lower()
    if not level:
        return "provider default"
    if provider == "anthropic":
        if level == "off":
            return "thinking disabled"
        limit = get_max_tokens()
        budget = min(_THINKING_BUDGETS[level], limit - 1)
        if budget < 1024:
            return "thinking disabled (max_tokens too small; raise it above 1024)"
        return f"thinking budget {budget} tokens (capped by max_tokens={limit})"
    if provider == "ollama":
        value = "high" if level == "max" else level
        return "think=false" if level == "off" else f"think={value}"
    if provider == "openrouter":
        return "reasoning.enabled=false" if level == "off" else f"reasoning_effort={level}"
    if provider in ("openai", "groq"):
        return "provider default" if level == "off" else f"reasoning_effort={level}"
    if provider == "llamacpp":
        return "chat_template_kwargs.enable_thinking=" + ("false" if level == "off" else "true")
    return "provider default" if level == "off" else f"reasoning_effort={level}"


def apply_reasoning_options(
    payload: dict,
    *,
    provider: str | None = None,
    max_tokens: int | None = None,
) -> dict:
    """Attach the provider-native reasoning switch to a request payload.

    The same user level maps to different wire formats:

    - llama.cpp local templates: ``chat_template_kwargs.enable_thinking``
    - Ollama native API: ``think: false | low | medium | high``
    - OpenAI/Groq/vLLM: ``reasoning_effort``
    - OpenRouter/OpenAI/Groq: ``reasoning_effort``
    - Anthropic: ``thinking.budget_tokens``

    ``off`` is sent explicitly where the backend supports it (llama.cpp,
    Ollama, OpenRouter, Anthropic).  OpenAI-compatible APIs that have no
    true off switch are left at the provider default rather than risking an
    unsupported field.
    """
    level = get_thinking()
    if not level:
        return payload
    provider = (provider or PROVIDER_ACTUAL).lower()

    if provider == "anthropic":
        if level == "off":
            payload.pop("thinking", None)
            return payload
        limit = int(max_tokens or payload.get("max_tokens") or get_max_tokens())
        budget = min(_THINKING_BUDGETS[level], limit - 1)
        if budget >= 1024:
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
            # Anthropic requires temperature=1 when extended thinking is on.
            if "temperature" in payload:
                payload["temperature"] = 1.0
        return payload

    if provider == "ollama":
        payload["think"] = False if level == "off" else ("high" if level == "max" else level)
        return payload

    if provider == "openrouter":
        if level == "off":
            payload.pop("reasoning_effort", None)
            payload["reasoning"] = {"enabled": False}
        else:
            payload.pop("reasoning", None)
            payload["reasoning_effort"] = "high" if level == "max" else level
        return payload

    if provider in ("openai", "groq"):
        if level == "off":
            payload.pop("reasoning_effort", None)
            return payload
        payload["reasoning_effort"] = "high" if level == "max" else level
        return payload

    if provider == "llamacpp":
        kwargs = dict(payload.get("chat_template_kwargs") or {})
        kwargs["enable_thinking"] = level != "off"
        payload["chat_template_kwargs"] = kwargs
        return payload

    if level != "off":
        payload["reasoning_effort"] = "high" if level == "max" else level
    return payload


def status_details() -> str:
    """Return the backend settings most useful during a local-agent session."""
    level = get_thinking()
    reasoning = f"{level} ({thinking_status()})" if level else "provider default"
    return (
        f"{status_line()}  ·  endpoint: {get_chat_url()}  ·  "
        f"max tokens: {MAX_TOKENS}  ·  retries: {LLM_RETRIES}  ·  "
        f"reasoning: {reasoning}"
    )


def diagnose(timeout: float = 3.0) -> list[str]:
    """Probe the configured OpenAI-compatible server without generating text."""
    base = BASE_URL[:-3] if BASE_URL.endswith("/v1") else BASE_URL
    targets = [f"{BASE_URL}/models", f"{base}/health"]
    results = []
    try:
        with httpx.Client(timeout=timeout, headers=get_headers()) as client:
            for target in targets:
                try:
                    response = client.get(target)
                    if response.status_code < 400:
                        results.append(f"OK  {target}  ({response.status_code})")
                    else:
                        body = response.text.strip().replace("\n", " ")[:160]
                        results.append(f"ERR {target}  ({response.status_code}) {body}")
                except (httpx.ConnectError, httpx.TimeoutException) as exc:
                    results.append(f"ERR {target}  {exc}")
    except Exception as exc:
        results.append(f"ERR unable to inspect backend: {exc}")
    return results


def _http_error_message(response: httpx.Response, prefix: str = "") -> str:
    """Return a safe error message for a response opened with ``stream()``.

    A streamed response has no ``content``/``text`` until it has been read.
    Read it once while the response is still usable, and avoid accessing
    ``response.text`` if that read itself fails.
    """
    try:
        body = response.read()
        detail = body.decode(response.encoding or "utf-8", errors="replace")
    except Exception as exc:
        detail = f"(response body unavailable: {exc})"
    if not detail.strip():
        detail = "(server returned an empty body; inspect the llama-server terminal)"
    detail = detail[:200]
    label = f"{prefix} " if prefix else ""
    return f"{label}HTTP {response.status_code}: {detail}"


# ── Streaming Chat (OpenAI-compatible SSE) ─────────────────────────────────────

def iter_chat_events(
    messages: list,
    tools: list | None = None,
):
    """
    Stream chat completions from the configured provider.
    Yields structured events compatible with the ConsoleRenderer.
    
    Event types:
      llm_start        → label
      llm_first_output → (no data, signals first token received)
      reasoning_delta  → text
      assistant_delta  → text
      tool_call_delta  → index, name, arguments
      assistant_done   → message, finish_reason, usage
      error            → message
    """
    # Strict Jinja templates (Qwen3 with --jinja) forbid mid-conversation
    # ``system`` messages. Normalize before transport.
    messages = _normalize_messages_for_template(messages)
    payload: dict[str, Any] = {
        "model": get_model(),
        "messages": messages,
        "temperature": get_temperature(),
        "max_tokens": get_max_tokens(),
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    payload = apply_reasoning_options(payload)

    yield {"type": "llm_start", "label": "Thinking…"}
    first_token = True

    full_content = ""
    tool_calls_acc: dict[int, dict] = {}
    finish_reason = "stop"
    usage: dict = {}

    url = get_chat_url()
    headers = get_headers()
    model_name = get_model()

    try:
        with httpx.Client(timeout=180) as client:
            if PROVIDER_ACTUAL == "anthropic":
                yield from _stream_anthropic(client, url, headers, model_name, messages, tools, payload)
                return

            with client.stream(
                "POST", url, json=payload, headers=headers
            ) as resp:
                # Consume the body while the stream is open.  Calling
                # response.text in an outer exception handler is too late:
                # httpx closes streamed responses when this context exits.
                if resp.status_code >= 400:
                    message = _http_error_message(resp)
                    raise ProviderError(
                        message,
                        status_code=resp.status_code,
                        retryable=resp.status_code in (408, 425, 429, 500, 502, 503, 504),
                    )

                # Handle Ollama native format separately
                if PROVIDER_ACTUAL == "ollama" and "v1" not in url:
                    yield from _stream_ollama_native(
                        resp, first_token, full_content, tool_calls_acc, finish_reason, usage
                    )
                    return

                for raw_line in resp.iter_lines():
                    if not raw_line.startswith("data: "):
                        continue
                    data = raw_line[6:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue

                    choices = chunk.get("choices", [])
                    choice = choices[0] if choices else {}
                    delta = choice.get("delta", {})
                    fr = choice.get("finish_reason")
                    if fr:
                        finish_reason = fr

                    # Reasoning/thinking token (multi-server compatible)
                    reasoning = (
                        delta.get("reasoning_content")
                        or delta.get("reasoning")
                        or delta.get("thinking")
                    )

                    # Stop spinner on first output
                    if first_token and (
                        delta.get("content") or reasoning or delta.get("tool_calls")
                    ):
                        yield {"type": "llm_first_output"}
                        first_token = False

                    if reasoning:
                        yield {"type": "reasoning_delta", "text": reasoning}

                    # Text token
                    token = delta.get("content") or ""
                    if token:
                        full_content += token
                        yield {"type": "assistant_delta", "text": token}

                    # Tool call delta accumulation
                    for tc_delta in delta.get("tool_calls", []):
                        idx = tc_delta.get("index", 0)
                        if idx not in tool_calls_acc:
                            tool_calls_acc[idx] = {
                                "id": "",
                                "name": "",
                                "arguments": "",
                            }
                        entry = tool_calls_acc[idx]

                        if tc_delta.get("id"):
                            entry["id"] = tc_delta["id"]
                        fn = tc_delta.get("function", {})
                        if fn.get("name"):
                            delta_name = fn["name"]
                            entry["name"] += delta_name
                        if fn.get("arguments"):
                            delta_args = fn["arguments"]
                            entry["arguments"] += delta_args

                        yield {
                            "type": "tool_call_delta",
                            "index": idx,
                            "name": fn.get("name", ""),
                            "arguments": fn.get("arguments", ""),
                        }

                    if "usage" in chunk:
                        usage = canonical_usage(chunk["usage"])

    except ProviderError:
        raise
    except httpx.HTTPStatusError as e:
        raise ProviderError(
            _http_error_message(e.response),
            status_code=e.response.status_code,
            retryable=e.response.status_code in (408, 425, 429, 500, 502, 503, 504),
        ) from e
    except (httpx.ConnectError, httpx.TimeoutException) as e:
        raise ProviderError(
            f"Cannot reach {PROVIDER_ACTUAL} at {url} — is it running? ({e})",
            retryable=True,
        ) from e
    except KeyboardInterrupt:
        yield {"type": "error", "message": "Interrupted by user."}
        raise

    # Assemble tool_calls list
    tool_calls_list = []
    for idx in sorted(tool_calls_acc):
        tc = tool_calls_acc[idx]
        if tc["name"]:
            tool_calls_list.append({
                "id": tc["id"] or f"call_{idx}_{int(time.time())}",
                "type": "function",
                "function": {
                    "name": tc["name"],
                    "arguments": tc["arguments"] or "{}",
                },
            })

    msg = {"role": "assistant", "content": full_content or None}
    if tool_calls_list:
        msg["tool_calls"] = tool_calls_list

    yield {
        "type": "assistant_done",
        "message": msg,
        "finish_reason": finish_reason,
        "usage": usage,
    }


def _stream_anthropic(client, url, headers, model, messages, tools, payload):
    """Handle Anthropic-specific API format."""
    # Convert OpenAI messages to Anthropic format
    system_msg = ""
    anthropic_messages = []
    for m in messages:
        if m["role"] == "system":
            system_msg = m.get("content", "")
        elif m["role"] in ("user", "assistant"):
            anthropic_messages.append({
                "role": m["role"],
                "content": m.get("content", ""),
            })
        elif m["role"] == "tool":
            # Anthropic uses tool_result content blocks
            anthropic_messages.append({
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": m.get("tool_call_id", ""),
                        "content": m.get("content", ""),
                    }
                ],
            })

    # Convert tool definitions to Anthropic format
    anthropic_tools = None
    if tools:
        anthropic_tools = []
        for t in tools:
            fn = t.get("function", {})
            anthropic_tools.append({
                "name": fn["name"],
                "description": fn.get("description", ""),
                "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
            })

    ant_payload = {
        "model": model,
        "max_tokens": get_max_tokens(),
        "messages": anthropic_messages,
        "stream": True,
    }
    if system_msg:
        ant_payload["system"] = system_msg
    if anthropic_tools:
        ant_payload["tools"] = anthropic_tools
    ant_payload = apply_reasoning_options(
        ant_payload, provider="anthropic", max_tokens=ant_payload.get("max_tokens")
    )

    yield {"type": "llm_start", "label": "Thinking…"}
    first_token = True
    full_content = ""
    finish_reason = "stop"
    usage = {}
    current_tool_name = ""
    current_tool_input = ""
    tool_calls_list = []

    try:
        with client.stream("POST", url, json=ant_payload, headers=headers) as resp:
            if resp.status_code >= 400:
                message = _http_error_message(resp, "Anthropic")
                raise ProviderError(
                    message,
                    status_code=resp.status_code,
                    retryable=resp.status_code in (408, 425, 429, 500, 502, 503, 504),
                )
            for raw_line in resp.iter_lines():
                if not raw_line.startswith("data: "):
                    continue
                data = raw_line[6:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue

                chunk_type = chunk.get("type", "")

                if first_token and chunk_type in ("content_block_start", "content_block_delta", "message_start"):
                    yield {"type": "llm_first_output"}
                    first_token = False

                if chunk_type == "message_start":
                    # Anthropic places input usage inside ``message`` on the
                    # first SSE event; the final output count arrives later.
                    usage = canonical_usage(
                        chunk.get("message", {}).get("usage", chunk.get("usage", usage))
                    )

                elif chunk_type == "content_block_start":
                    block = chunk.get("content_block", {})
                    if block.get("type") == "tool_use":
                        current_tool_name = block.get("name", "")
                        current_tool_input = ""

                elif chunk_type == "content_block_delta":
                    delta = chunk.get("delta", {})
                    if delta.get("type") == "text_delta":
                        token = delta.get("text", "")
                        full_content += token
                        yield {"type": "assistant_delta", "text": token}
                    elif delta.get("type") == "input_json_delta":
                        current_tool_input += delta.get("partial_json", "")

                elif chunk_type == "message_delta":
                    delta = chunk.get("delta", {})
                    if delta.get("stop_reason"):
                        finish_reason = delta["stop_reason"]
                    # The opening Anthropic event has input tokens and the
                    # closing event commonly has only output tokens. Merge
                    # them so the loop receives the complete server report.
                    usage = canonical_usage({**usage, **chunk.get("usage", {})})

                elif chunk_type == "content_block_stop":
                    if current_tool_name:
                        try:
                            parsed_args = json.loads(current_tool_input or "{}")
                        except json.JSONDecodeError:
                            parsed_args = {}
                        tool_calls_list.append({
                            "id": f"toolu_{int(time.time())}",
                            "type": "function",
                            "function": {
                                "name": current_tool_name,
                                "arguments": json.dumps(parsed_args),
                            },
                        })
                        current_tool_name = ""
                        current_tool_input = ""

    except ProviderError:
        raise
    except httpx.HTTPStatusError as e:
        raise ProviderError(
            _http_error_message(e.response, "Anthropic"),
            status_code=e.response.status_code,
            retryable=e.response.status_code in (408, 425, 429, 500, 502, 503, 504),
        ) from e
    except (httpx.ConnectError, httpx.TimeoutException) as e:
        raise ProviderError(
            f"Cannot reach Anthropic at {url} — is it running? ({e})",
            retryable=True,
        ) from e
    except KeyboardInterrupt:
        yield {"type": "error", "message": "Interrupted by user."}
        raise

    msg = {"role": "assistant", "content": full_content or None}
    if tool_calls_list:
        msg["tool_calls"] = tool_calls_list

    yield {
        "type": "assistant_done",
        "message": msg,
        "finish_reason": finish_reason,
        "usage": usage,
    }


def _stream_ollama_native(resp, first_token, full_content, tool_calls_acc, finish_reason, usage):
    """Handle Ollama's native API streaming format (for Ollama < 0.3.0)."""
    first_token_flag = [first_token]
    full = [full_content]
    tc_acc = tool_calls_acc
    fr = [finish_reason]
    usg = usage

    for raw_line in resp.iter_lines():
        if not raw_line.strip():
            continue
        try:
            chunk = json.loads(raw_line)
        except json.JSONDecodeError:
            continue

        if first_token_flag[0] and chunk.get("message"):
            yield {"type": "llm_first_output"}
            first_token_flag[0] = False

        message = chunk.get("message", {})
        token = message.get("content", "")

        if token:
            full[0] += token
            yield {"type": "assistant_delta", "text": token}

        if chunk.get("done"):
            fr[0] = "stop"
            # Native Ollama sends these counts only on the terminal chunk.
            usg.update(canonical_usage(chunk))
            break

        if "tool_calls" in chunk:
            # Ollama tool call format
            tc = chunk["tool_calls"]
            for i, call in enumerate(tc):
                fn = call.get("function", {})
                tc_acc[i] = {
                    "id": f"ollama_call_{i}_{int(time.time())}",
                    "name": fn.get("name", ""),
                    "arguments": json.dumps(fn.get("arguments", {})),
                }

    # Reconstruct final message
    tool_calls_list = []
    for idx in sorted(tc_acc):
        tc_entry = tc_acc[idx]
        if tc_entry["name"]:
            tool_calls_list.append({
                "id": tc_entry["id"],
                "type": "function",
                "function": {
                    "name": tc_entry["name"],
                    "arguments": tc_entry["arguments"] or "{}",
                },
            })

    msg = {"role": "assistant", "content": full[0] or None}
    if tool_calls_list:
        msg["tool_calls"] = tool_calls_list

    yield {
        "type": "assistant_done",
        "message": msg,
        "finish_reason": fr[0],
        "usage": usg,
    }


# ── Synchronous (non-streaming) generation ─────────────────────────────────────

def generate(system_prompt: str | None, user_prompt: str | None, max_tokens: int = 512, messages: list | None = None) -> str:
    """Simple synchronous LLM call for lightweight sub-tasks (memory, OOTB, etc.)."""
    msgs = messages if messages is not None else [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    msgs = _normalize_messages_for_template(msgs)
    payload = {
        "model": get_model(),
        "messages": msgs,
        "temperature": 0.3,
        "max_tokens": max_tokens,
        "stream": False,
    }
    payload = apply_reasoning_options(payload, max_tokens=max_tokens)
    url = get_chat_url()
    headers = get_headers()

    try:
        with httpx.Client(timeout=300.0) as client:
            if PROVIDER_ACTUAL == "anthropic":
                return _anthropic_generate(client, url, headers, system_prompt, user_prompt, max_tokens, payload)

            resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        return f"Error generating: {e}"


def _anthropic_generate(client, url, headers, system_prompt, user_prompt, max_tokens, payload):
    """Anthropic non-streaming generation."""
    ant_payload = {
        "model": get_model(),
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": user_prompt}],
    }
    if system_prompt:
        ant_payload["system"] = system_prompt
    ant_payload = apply_reasoning_options(
        ant_payload, provider="anthropic", max_tokens=max_tokens
    )

    resp = client.post(url, json=ant_payload, headers=headers)
    resp.raise_for_status()
    data = resp.json()
    return data["content"][0]["text"].strip()


def quick_call(prompt: str, max_tokens: int = 200) -> str:
    """Minimal synchronous call for quick sub-tasks."""
    try:
        payload = {
            "model": get_model(),
            "messages": _normalize_messages_for_template([{"role": "user", "content": prompt}]),
            "max_tokens": max_tokens,
            "temperature": 0.3,
            "stream": False,
        }
        payload = apply_reasoning_options(payload, max_tokens=max_tokens)
        url = get_chat_url()
        headers = get_headers()
        with httpx.Client(timeout=30) as client:
            if PROVIDER_ACTUAL == "anthropic":
                return _anthropic_generate(
                    client, url, headers, None, prompt, max_tokens, payload
                )
            resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            if PROVIDER_ACTUAL == "anthropic":
                return data["content"][0]["text"].strip()
            return data.get("choices", [{}])[0].get("message", {}).get("content", "")
    except Exception as e:
        return f"[LLM call failed: {e}]"


def configure(
    *,
    provider: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    thinking: str | None = None,
):
    """Override provider globals at runtime (CLI > env > config > defaults)."""
    global PROVIDER, PROVIDER_ACTUAL, BASE_URL, MODEL, TEMPERATURE, MAX_TOKENS
    if provider:
        PROVIDER = provider.lower().strip()
        PROVIDER_ACTUAL = PROVIDER
    if base_url:
        BASE_URL = base_url.rstrip("/")
        # re-derive actual if not explicitly set
        if not provider:
            if "openrouter" in BASE_URL.lower():
                PROVIDER_ACTUAL = "openrouter"
            elif "api.openai.com" in BASE_URL.lower():
                PROVIDER_ACTUAL = "openai"
            elif "api.groq.com" in BASE_URL.lower():
                PROVIDER_ACTUAL = "groq"
            elif "ollama" in BASE_URL.lower() or "11434" in BASE_URL:
                PROVIDER_ACTUAL = "ollama"
            elif "8083" in BASE_URL or "127.0.0.1" in BASE_URL or "localhost" in BASE_URL:
                PROVIDER_ACTUAL = "llamacpp"
    if model:
        MODEL = model
    if temperature is not None:
        TEMPERATURE = float(temperature)
    if max_tokens is not None:
        MAX_TOKENS = int(max_tokens)
    if thinking is not None:
        set_thinking(thinking)


def status_line() -> str:
    """Return a compact status line for the REPL toolbar."""
    model_name = get_model()
    provider_name = PROVIDER_ACTUAL.upper()
    return f"{provider_name} · {model_name}"
