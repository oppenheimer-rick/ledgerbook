"""A small, provider-agnostic agent loop.

The terminal UI, provider adapter, and tool registry are deliberately injected
into this controller.  That makes the loop usable by the CLI, coding mode,
tests, and future UI clients without copying the ReAct machinery into each
entry point.

TOOL SYNTHESIS: the loop can observe a tool registry that grows at runtime,
but growth is policy-controlled outside this controller. `synthesize_tool`
is disabled unless the application explicitly enables it, and every tool call
is validated against its JSON schema before the handler runs.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from tools.schema import validate_arguments


@dataclass
class LoopConfig:
    max_steps: int = 50
    max_retries: int = 2
    max_empty_responses: int = 3
    max_continuations: int = 3
    max_repeated_tool_calls: int = 5


@dataclass
class LoopResult:
    status: str = "running"
    final_message: str = ""
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    token_usage_source: str = "unavailable"
    token_usage_reported_steps: int = 0
    token_usage_missing_steps: int = 0
    tool_calls: int = 0
    stop_reason: str = ""
    error: str = ""
    trace: list[dict[str, Any]] = field(default_factory=list)


class GenericAgentLoop:
    """Run a bounded observe → decide → act → verify loop.

    ``llm_call`` must return ``(message, finish_reason, usage)``.  Callbacks
    keep workspace-specific policy outside this controller:

    - ``before_step`` may mutate the message list (file-change notices,
      context compaction, mission state, and similar grounding).
    - ``tool_guard`` can reject a tool call before it runs.
    - ``after_tool`` receives the result and may append follow-up messages.
    """

    def __init__(
        self,
        *,
        messages: list[dict],
        tools: list[dict],
        tool_map: dict[str, Callable[[dict], Any]],
        llm_call: Callable[[list[dict], list[dict], Any], tuple],
        renderer: Any,
        config: LoopConfig | None = None,
        repair_args: Callable[[str, str], str] | None = None,
        before_step: Callable[[int, list[dict]], None] | None = None,
        tool_guard: Callable[[str, dict], str | None] | None = None,
        after_tool: Callable[[str, dict, Any, bool, list[dict]], None] | None = None,
        append_tool_result: Callable[[str, dict, Any, bool], None] | None = None,
        info: Callable[[str], None] | None = None,
        error: Callable[[str], None] | None = None,
        interrupted: Callable[[], bool] | None = None,
    ):
        self.messages = messages
        self.tools = tools
        self.tool_map = tool_map
        self.llm_call = llm_call
        self.renderer = renderer
        self.config = config or LoopConfig()
        self.repair_args = repair_args or (lambda raw, _name: raw)
        self.before_step = before_step
        self.tool_guard = tool_guard
        self.after_tool = after_tool
        self.append_tool_result = append_tool_result
        self.info = info or (lambda _text: None)
        self.error = error or (lambda _text: None)
        self.interrupted = interrupted or (lambda: False)
        self._tool_history: list[tuple[str, str]] = []
        self._empty_responses = 0
        self._continuations = 0
        self._schemas = self._build_schema_map(self.tools)

    @staticmethod
    def _build_schema_map(tools: list[dict]) -> dict[str, dict]:
        schemas: dict[str, dict] = {}
        for tool in tools:
            function = tool.get("function", {})
            name = function.get("name")
            if name:
                schemas[name] = function.get("parameters") or {
                    "type": "object",
                    "properties": {},
                }
        return schemas

    @staticmethod
    def _reported_usage(usage: dict | None) -> tuple[int, int, bool]:
        """Read canonical, provider-reported token counts without estimating.

        An absent usage block means the provider did not report telemetry.  It
        must not be turned into an apparently precise local prediction.
        """
        usage = usage or {}
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        known = any(isinstance(value, (int, float)) and not isinstance(value, bool)
                    for value in (prompt, completion))
        return (
            max(0, int(prompt)) if isinstance(prompt, (int, float)) and not isinstance(prompt, bool) else 0,
            max(0, int(completion)) if isinstance(completion, (int, float)) and not isinstance(completion, bool) else 0,
            known,
        )

    def run(self) -> LoopResult:
        result = LoopResult()
        try:
            for step in range(1, self.config.max_steps + 1):
                result.steps = step
                if self.interrupted():
                    return self._stop(result, "interrupted")

                # Hot-reload dynamic tools if registry grew (forge support)
                try:
                    from tools.registry import TOOLS as _REG_TOOLS, TOOL_MAP as _REG_MAP
                    # Sync any newly forged tools into this loop's view
                    if len(_REG_TOOLS) != len(self.tools):
                        # Preserve reference identity but sync content if lists diverged
                        existing = {t.get("function", {}).get("name") for t in self.tools}
                        for t in _REG_TOOLS:
                            n = t.get("function", {}).get("name")
                            if n not in existing:
                                self.tools.append(t)
                    # Sync map
                    for k, v in _REG_MAP.items():
                        if k not in self.tool_map:
                            self.tool_map[k] = v
                except Exception:
                    pass

                # Tool schemas may have changed via an explicitly enabled forge.
                self._schemas = self._build_schema_map(self.tools)

                if self.before_step:
                    self.before_step(step, self.messages)
                result.trace.append({"event": "step_started", "step": step})
                # Trace current tool count for forge verification
                result.trace.append({"event": "tools_available", "count": len(self.tools), "names": [t.get("function", {}).get("name") for t in self.tools[:8]]})

                if hasattr(self.renderer, "step"):
                    self.renderer.step = step
                self._repair_previous_tool_calls()

                response = self._request(step)
                if response is None:
                    return self._stop(result, "llm_error")
                message, finish_reason, usage = response
                result.trace.append({
                    "event": "model_response",
                    "step": step,
                    "finish_reason": finish_reason,
                })
                prompt_tokens, completion_tokens, usage_reported = self._reported_usage(usage)
                result.input_tokens += prompt_tokens
                result.output_tokens += completion_tokens
                if usage_reported:
                    result.token_usage_reported_steps += 1
                else:
                    result.token_usage_missing_steps += 1
                if result.token_usage_reported_steps and result.token_usage_missing_steps:
                    result.token_usage_source = "partial-provider-reported"
                elif result.token_usage_reported_steps:
                    result.token_usage_source = "provider-reported"
                self.messages.append(message)

                calls = self._tool_calls(message)
                result.tool_calls += len(calls)

                if not calls:
                    decision = self._handle_text(message, finish_reason, result)
                    if decision == "continue":
                        continue
                    return self._stop(result, decision, message.get("content") or "")

                self._execute_tools(calls, result)
                if result.status == "blocked":
                    return result

            self.error(f"Reached max steps ({self.config.max_steps}).")
            return self._stop(result, "max_steps")
        except KeyboardInterrupt:
            return self._stop(result, "interrupted")

    def _request(self, step: int) -> tuple | None:
        attempt = 0
        while True:
            try:
                return self.llm_call(self.messages, self.tools, self.renderer)
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                msg = str(exc).lower()
                if any(k in msg for k in ("context length","maximum context","too many tokens","token limit","context_length_exceeded")):
                    try:
                        from ui.console import ui_context_warning
                        ui_context_warning(str(exc)[:120], "Provider 400 — context full")
                    except Exception:
                        pass
                    return None
                retryable = bool(getattr(exc, "retryable", False))
                if retryable and attempt < self.config.max_retries:
                    attempt += 1
                    delay = min(8, 2 ** (attempt - 1))
                    self.info(
                        f"Temporary model failure; retrying in {delay}s "
                        f"({attempt}/{self.config.max_retries})…"
                    )
                    time.sleep(delay)
                    continue

                message = str(exc)
                if not retryable:
                    self.error(f"Model request failed at step {step}: {message}")
                self.info("Request stopped. Check /status or /doctor, then try again.")
                return None

    def _repair_previous_tool_calls(self) -> None:
        for message in self.messages:
            if message.get("role") != "assistant":
                continue
            for call in message.get("tool_calls") or []:
                function = call.get("function", {})
                raw = function.get("arguments", "{}")
                function["arguments"] = self.repair_args(raw, function.get("name", ""))

    def _tool_calls(self, message: dict) -> list[dict]:
        calls = list(message.get("tool_calls") or [])
        if calls or not message.get("content"):
            return calls

        # Compatibility for local models that emit the old XML tool format.
        for match in re.finditer(r"<tool_call>([\s\S]*?)</tool_call>", message["content"]):
            block = match.group(1)
            name_match = re.search(r"<function=([^>]+)>", block)
            if not name_match:
                continue
            args = {
                item.group(1).strip(): item.group(2).strip()
                for item in re.finditer(
                    r"<parameter=([^>]+)>([\s\S]*?)</parameter>", block
                )
            }
            calls.append({
                "id": f"xml_{int(time.time() * 1000)}_{len(calls)}",
                "type": "function",
                "function": {"name": name_match.group(1).strip(), "arguments": json.dumps(args)},
            })
        return calls

    def _handle_text(self, message: dict, finish_reason: str, result: LoopResult) -> str:
        content = (message.get("content") or "").strip()
        if finish_reason == "length":
            try:
                from ui.console import ui_context_warning
                ui_context_warning(f"finish_reason=length at step {result.steps}", "LLM truncation")
            except Exception:
                pass
            self._continuations += 1
            if self._continuations > self.config.max_continuations:
                self.info("Continuation limit reached; returning the partial result.")
                return "complete"
            self.info("Response reached its token limit; continuing…")
            self.messages.append({"role": "user", "content": "Continue from exactly where you stopped."})
            return "continue"

        if not content:
            self._empty_responses += 1
            if self._empty_responses >= self.config.max_empty_responses:
                self.error("The model returned too many empty responses.")
                return "empty_response"
            self.info("The model returned no text; asking it to continue…")
            self.messages.append({
                "role": "user",
                "content": "Continue with the next useful action or provide a concise status update.",
            })
            return "continue"

        self._empty_responses = 0
        return "complete"

    def _execute_tools(self, calls: list[dict], result: LoopResult) -> None:
        for call in calls:
            function = call.get("function", {})
            name = function.get("name", "")
            raw_args = function.get("arguments", "{}")
            try:
                args = json.loads(self.repair_args(raw_args, name))
                if not isinstance(args, dict):
                    raise ValueError("tool arguments must be a JSON object")
            except Exception as exc:
                args = {}
                tool_result = f"ERROR: invalid arguments for {name}: {exc}"
                failed = True
            else:
                schema_error = validate_arguments(self._schemas.get(name), args)
                if schema_error:
                    tool_result = f"ERROR: invalid arguments for {name}: {schema_error}"
                    failed = True
                else:
                    guard_error = self.tool_guard(name, args) if self.tool_guard else None
                    if guard_error:
                        tool_result, failed = guard_error, True
                    else:
                        handler = self.tool_map.get(name)
                        if not handler:
                            tool_result, failed = f"ERROR: unknown tool '{name}'", True
                        else:
                            try:
                                tool_result = handler(args)
                                failed = str(tool_result).startswith("ERROR")
                            except KeyboardInterrupt:
                                raise
                            except Exception as exc:
                                tool_result, failed = f"ERROR: tool {name} failed: {exc}", True

            sig = f"{name}:{json.dumps(args, sort_keys=True) if isinstance(args, dict) else str(args)}"
            self._tool_history.append(sig)
            result.trace.append({
                "event": "tool",
                "name": name,
                "ok": not failed,
            })
            if hasattr(self.renderer, "handle"):
                self.renderer.handle({"type": "tool_call_queued", "name": name, "args": args})
                self.renderer.handle({
                    "type": "tool_call_result",
                    "name": name,
                    "args": args,
                    "result": tool_result,
                    "error": failed,
                })
            if self.append_tool_result:
                self.append_tool_result(name, args, tool_result, failed)
            self.messages.append({
                "role": "tool",
                "tool_call_id": call.get("id", f"call_{result.tool_calls}"),
                "content": str(tool_result),
            })
            if self.after_tool:
                self.after_tool(name, args, tool_result, failed, self.messages)

        recent = self._tool_history[-12:]
        for call_sig, count in ((item, recent.count(item)) for item in set(recent)):
            if count >= self.config.max_repeated_tool_calls:
                call_name = call_sig.split(":", 1)[0]
                self.info(f"Loop guard stopped repeated tool calls: {call_name} ({count} identical calls).")
                result.status = "blocked"
                result.stop_reason = "repeated_tool_call"
                result.error = f"repeated tool call: {call_name}"
                return

    @staticmethod
    def _stop(result: LoopResult, status: str, final_message: str = "") -> LoopResult:
        result.status = status
        result.stop_reason = result.stop_reason or status
        result.final_message = final_message
        return result
