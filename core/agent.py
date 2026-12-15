import os
import re
import time
import json
import httpx
from pathlib import Path
from collections import Counter
from typing import Any

from ui.console import C, co, dim, ui_header, ui_info, ui_error, ConsoleRenderer
from core.prompts import SYSTEM_CODING, SYSTEM_GENERAL
from core.context import compress_past_tools, manage_context
from core.config import SESSIONS_DIR
from core.session import session_save
from tools.registry import TOOLS, TOOL_MAP, tool_result_append
from tools.sentinel import sentinel_map_codebase
from core.state import ACTIVE_FILES, AGENT_MODIFIED_FILES, ACTIVE_MESSAGES, FILE_CHANGES_QUEUE
import providers
from memory import save as memory_save
from core.coding_run import CodingRun, STAGE_TOOLS, run_test_command
from core.generic_loop import GenericAgentLoop, LoopConfig

# Global constants for loop limits
TODO_FILE = ".agent_todo.json"
MAX_STEPS = 500  # hard cap on agentic loop iterations
PYTHON_TIMEOUT = 30  # seconds for sandboxed python

class AgentInterrupted(Exception):
    """Raised when the user interrupts an active agent run."""

def repair_json_args(raw_args: str, fn_name: str = "") -> str:
    """Attempt to repair truncated or malformed JSON arguments from local LLMs."""
    if not raw_args:
        return raw_args
    fixed = raw_args.strip()

    # Strip markdown code block formatting if present
    if fixed.startswith("```"):
        lines = fixed.splitlines()
        if len(lines) > 1 and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        fixed = "\n".join(lines).strip()

    # Check if already valid JSON
    try:
        json.loads(fixed)
        return fixed
    except json.JSONDecodeError:
        pass

    # 1. Fix unescaped newlines/tabs which local LLMs often output raw
    attempt = fixed.replace("\n", "\\n").replace("\t", "\\t")
    try:
        json.loads(attempt)
        return attempt
    except json.JSONDecodeError:
        pass

    # 2. Balance quotes
    if attempt.count('"') % 2 != 0:
        attempt += '"'

    # 3. Ensure it ends with a brace
    if not attempt.endswith("}"):
        if not attempt.endswith('"'):
            attempt += '"'
        attempt += "}"

    try:
        json.loads(attempt)
        return attempt
    except json.JSONDecodeError:
        import ast
        try:
            parsed = ast.literal_eval(fixed)
            if isinstance(parsed, dict):
                return json.dumps(parsed)
        except Exception:
            pass
        return raw_args

def llm_generate(system_prompt: str, user_prompt: str, max_tokens: int = 4096) -> str:
    """Direct, synchronous call to the LLM backend via provider abstraction."""
    return providers.generate(system_prompt, user_prompt, max_tokens)

def iter_chat_events(messages: list, tools: list = None):
    """Stream chat completions from the configured provider."""
    try:
        yield from providers.iter_chat_events(messages, tools)
    except KeyboardInterrupt:
        yield {"type": "error", "message": "Interrupted by user."}
        raise AgentInterrupted()

def stream_chat(
    messages: list, tools: list = None, renderer: ConsoleRenderer = None
) -> tuple:
    """Stream from the configured provider."""
    renderer = renderer or ConsoleRenderer()
    final = None
    try:
        for event in iter_chat_events(messages, tools):
            renderer.handle(event)
            if event.get("type") == "assistant_done":
                final = event
    except providers.ProviderError as exc:
        renderer.handle({"type": "error", "message": str(exc)})
        raise
    except KeyboardInterrupt:
        raise AgentInterrupted()
    finally:
        renderer.stop_spinner()

    if not final:
        raise RuntimeError("LLM stream ended without a final assistant message")
    return final["message"], final["finish_reason"], final["usage"]

def debug_stream(user_message: str):
    """Print raw stream timing so UI delays can be separated from server delays."""
    url = providers.get_chat_url()
    llm_base = providers.BASE_URL
    temperature = providers.get_temperature()
    print(dim(f"POST {url}  [{providers.status_line()}]"))
    started = last = time.monotonic()
    payload = {
        "model": providers.get_model(),
        "messages": [
            {"role": "system", "content": "Reply directly and briefly."},
            {"role": "user", "content": user_message},
        ],
        "temperature": temperature,
        "max_tokens": 512,
        "stream": True,
    }
    payload = providers.apply_reasoning_options(payload)
    with httpx.Client(timeout=180) as client:
        with client.stream(
            "POST", f"{llm_base}/chat/completions", json=payload
        ) as resp:
            if resp.status_code >= 400:
                print(co(C.RED, providers._http_error_message(resp)))
                return
            for raw_line in resp.iter_lines():
                now = time.monotonic()
                if not raw_line.startswith("data: "):
                    continue
                data = raw_line[6:].strip()
                if data == "[DONE]":
                    print(dim(f"[{now - started:6.2f}s +{now - last:5.2f}s] DONE"))
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    print(co(C.RED, f"[{now - started:6.2f}s] bad json: {data[:100]}"))
                    last = now
                    continue
                choice = chunk.get("choices", [{}])[0]
                delta = choice.get("delta", {})
                keys = ",".join(delta.keys()) or "-"
                content = (
                    delta.get("content")
                    or delta.get("reasoning_content")
                    or delta.get("reasoning")
                    or delta.get("thinking")
                    or ""
                )
                print(
                    dim(
                        f"[{now - started:6.2f}s +{now - last:5.2f}s] keys={keys} text={repr(content[:70])}"
                    )
                )
                last = now

def smart_search(topic: str, count: int = 1) -> str:
    """Dynamically brainstorm queries and perform multi-angle web search."""
    from web_search import search_web
    print(co(C.CYAN, f"  🧠 SmartSearch brainstorming {count} angle(s) for: '{topic}'..."))
    prompt = (
        "You are an expert search query architect. Given a search request, brainstorm "
        "highly specific keyword query variants to extract high-density facts. Keep queries under 6 words.\n\n"
        "Return a JSON list of strings, for example: [\"query variant 1\", \"query variant 2\", ...]"
    )
    res = llm_generate(prompt, f"Topic: {topic}", max_tokens=128)
    try:
        queries = json.loads(res.strip())
        if not isinstance(queries, list):
            queries = [topic]
    except Exception:
        # basic regex extractor if JSON parse fails
        queries = re.findall(r'"([^"]+)"', res)
        if not queries:
            queries = [topic]

    queries = queries[:count]
    combined_results = []
    for q in queries:
        print(dim(f"    🔍 Searching angle: {q}"))
        search_res = search_web(q, max_results=2)
        # Propagate STOP signal immediately — no point searching more queries
        if search_res.startswith("STOP:"):
            return search_res
        combined_results.append(f"=== {q} ===\n{search_res}")
        time.sleep(0.1)

    return "\n\n".join(combined_results)


def _replace_legacy_general_prompt(messages: list) -> None:
    """Drop the old injected workspace/memory prompt from resumed sessions."""
    for message in messages:
        content = message.get("content", "") if message.get("role") == "system" else ""
        if isinstance(content, str) and content.startswith("You are open-agent"):
            message["content"] = SYSTEM_GENERAL
            return


def run_agent(
    user_message: str,
    mode: str = "general",
    max_steps: int = 50,
    skip_preflight: bool = False,
    chat_history: list = None,
):
    """Main agentic ReAct runner loop."""
    # Coding is intentionally a separate, controller-owned workflow.  General
    # chat retains the legacy ReAct loop below.
    if mode == "coding":
        return run_coding_agent(user_message, max_steps=max_steps)
    # MCP tools are intentionally NOT auto-registered. External tools must be
    # reviewed and added explicitly; the main loop stays deterministic.
    system = SYSTEM_GENERAL

    if chat_history is None:
        chat_history = []

    is_fresh_session = not chat_history

    global ACTIVE_MESSAGES
    if is_fresh_session:
        messages = chat_history
        messages.append({"role": "system", "content": system})

        # Optional pre-warm (disabled by default to save 5s boot & KV cache)
        if os.environ.get("OPENAGENT_FORCE_WARMUP") == "1":
            try:
                prewarm_msgs = messages + [{"role": "user", "content": 'Reply with "yes"'}]
                providers.generate(
                    system_prompt=None,
                    user_prompt=None,
                    max_tokens=10,
                    messages=prewarm_msgs
                )
            except Exception:
                pass

        ACTIVE_MESSAGES = messages
    else:
        messages = chat_history
        # A resumed older session may still carry the former broad system
        # prompt with injected workspace and memory context. Replace that
        # initial agent prompt while preserving the user's conversation.
        _replace_legacy_general_prompt(messages)
        ACTIVE_MESSAGES = messages

    messages.append({"role": "user", "content": user_message})

    if is_fresh_session:
        if Path(TODO_FILE).exists():
            try:
                os.replace(TODO_FILE, f"{TODO_FILE}.bak")
            except Exception:
                pass

    return _run_generic_agent(
        messages=messages,
        user_message=user_message,
        mode=mode,
        max_steps=max_steps,
    )

def _run_generic_agent(
    *,
    messages: list,
    user_message: str,
    mode: str,
    max_steps: int,
) -> str:
    """Run the provider-agnostic controller and persist its session result."""
    import core.state

    core.state.IS_AGENT_RUNNING = True
    core.state.INTERRUPT_REQUESTED = False
    renderer = ConsoleRenderer()
    stop_search = {"value": False}
    # ── Dynamic Forge Loop Engineering: track sequential I/O to auto-prompt forge
    forge_state = {"search_chain": 0, "last_was_search": False, "forged_tools": []}
    # Precompute live vs local task to gate forge hints (avoid spam on local tasks)
    _low = user_message.lower()
    _live_keywords = ("weather", "temperature", "forecast", "stock", "price", "news", "latest", "current", "today", "fetch", "lookup", "api", "search")
    _local_keywords = ("inspect ", "where is", "find in this file", "current working directory", "list the", "git status", "read my file", "summarize", "show me the code", "refactor this", "explain this code", "fix bug in", "edit ")
    _is_local_task = any(p in _low for p in _local_keywords)
    _is_live_task = any(k in _low for k in _live_keywords) and not _is_local_task

    def before_step(step: int, history: list) -> None:
        changes = []
        while not FILE_CHANGES_QUEUE.empty():
            changes.append(FILE_CHANGES_QUEUE.get())
        if changes:
            ui_info(f"Workspace changed externally ({len(changes)} file(s)); refreshing context.")
            history.append({
                "role": "system",
                "content": "WORKSPACE UPDATE:\n" + "\n".join(
                    f"- {item['path']} was {item['type']}" for item in changes
                ),
            })

        compacted = manage_context(history)
        if compacted is not history:
            history.clear()
            history.extend(compacted)

    def tool_guard(name: str, _args: dict) -> str | None:
        if stop_search["value"] and name in {
            "search_web", "smart_search", "web_fetch", "scout_website"
        }:
            return "ERROR: search tools are disabled after a previous STOP signal"
        return None

    def after_tool(name: str, _args: dict, tool_result: Any, failed: bool, history: list) -> None:
        # Track search chain for forge detection
        if name in ("search_web", "smart_search", "web_fetch", "scout_website", "search_second_brain"):
            forge_state["search_chain"] += 1
            forge_state["last_was_search"] = True
        elif name == "synthesize_tool" and not failed and str(tool_result).startswith("SUCCESS"):
            # Extract forged tool name
            import re as _re
            m = _re.search(r"Tool '([^']+)'", str(tool_result))
            forged = m.group(1) if m else _args.get("name", "unknown")
            forge_state["forged_tools"].append(forged)
            forge_state["search_chain"] = 0
            ui_info(f"⚡ Forge loop: tool '{forged}' registered — will be available next turn")
            history.append({
                "role": "system",
                "content": (
                    f"✅ FORGED TOOL '{forged}' is now REGISTERED and callable. "
                    f"CALL `{forged}` on your NEXT turn with appropriate arguments — do NOT re-search. "
                    f"The tool is in your tool list now. Use it immediately to complete the task."
                ),
            })
        else:
            # Any non-search tool breaks the chain, but keep count for mixed patterns
            if name not in ("synthesize_tool",):
                # don't reset fully — just decay
                pass

        if not failed and str(tool_result).startswith("STOP:") and name in {
            "search_web", "smart_search", "web_fetch", "scout_website"
        }:
            stop_search["value"] = True
            history.append({
                "role": "system",
                "content": "Search is unavailable for this session. Do not call search tools again.",
            })

    optional_intuition = lambda: getattr(core.state, "INTERRUPT_REQUESTED", False)
    # System 1 is on for every generic loop by default.  Set INTUITION=0 for
    # an explicit System-2-only baseline comparison.
    if os.environ.get("INTUITION", "1") != "0":
        # System 1 is vendored and local-only.  The existing controller hooks
        # remain the authority boundary: redirect → before_step, veto →
        # tool_guard, force-stop → interrupted.
        from intuition.agent_bridge import IntuitionBridge, attach

        _itu = IntuitionBridge(say=ui_info, error=ui_error)
        before_step, tool_guard, optional_intuition = attach(
            _itu, before_step=before_step, tool_guard=tool_guard,
            interrupted=optional_intuition,
        )

    loop = GenericAgentLoop(
        messages=messages,
        tools=TOOLS,
        tool_map=TOOL_MAP,
        llm_call=stream_chat,
        renderer=renderer,
        config=LoopConfig(
            max_steps=max_steps,
            max_retries=providers.get_retries(),
        ),
        repair_args=repair_json_args,
        before_step=before_step,
        tool_guard=tool_guard,
        after_tool=after_tool,
        append_tool_result=tool_result_append,
        info=ui_info,
        error=ui_error,
        interrupted=optional_intuition,
    )
    try:
        result = loop.run()
        if result.steps > 1 or result.status != "complete":
            print(f"\n{dim('─' * 48)}")
            print(dim(
                f"  Tokens: {result.input_tokens} in / {result.output_tokens} out  ·  "
                f"{result.token_usage_source}  ·  Steps: {result.steps}  ·  Status: {result.status}"
            ))
        if result.final_message:
            memory_save(
                f"Task: {user_message[:300]}\nOutcome: {result.final_message[:700]}",
                "session",
            )
        try:
            session_save(
                [m for m in messages if m.get("role") in ("user", "assistant", "tool")],
                mode,
                user_message,
            )
        except Exception:
            pass
        return result.final_message
    finally:
        core.state.IS_AGENT_RUNNING = False


def _coding_tools(stage: str) -> list:
    """Return only schemas allowed in a coding stage (never dynamic tools)."""
    names = STAGE_TOOLS[stage]
    return [t for t in TOOLS if t.get("function", {}).get("name") in names]


def run_coding_agent(task: str, max_steps: int = 18) -> str:
    """Run inspect → plan → edit → verify → review → complete with hard gates."""
    run = CodingRun(task=task)
    ledger = []
    while run.state not in ("complete", "blocked"):
        stage = run.state
        prompt = (
            f"Coding task: {task}\nStage: {stage}\n"
            f"Run ledger: {json.dumps({'plan': run.implementation_plan, 'files': run.changed_files, 'verification': run.verification[-2:]})}\n"
            "Use only the provided tools. Be concise. "
            + ("Return a numbered implementation plan and acceptance checks; do not edit." if stage == "plan" else
               "State what is done or what evidence blocks progress after tools complete.")
        )
        messages = [{"role": "system", "content": "You are a careful coding assistant operating in a controller-enforced stage."},
                    {"role": "user", "content": prompt}]
        try:
            msg, _, _ = stream_chat(messages, _coding_tools(stage), ConsoleRenderer())
        except Exception as exc:
            run.advance("blocked", f"LLM call failed: {exc}"); break
        content = (msg.get("content") or "").strip()
        calls = msg.get("tool_calls") or []
        successful = True
        for call in calls:
            name = call["function"]["name"]
            try: args = json.loads(repair_json_args(call["function"].get("arguments", "{}"), name))
            except Exception: args = {}
            if name not in STAGE_TOOLS[stage]:
                successful = False; ledger.append(f"rejected tool {name}"); continue
            if name == "run_test_command":
                result = run_test_command(args.get("command", ""), args.get("cwd", "."), args.get("timeout", 60))
            else:
                handler = TOOL_MAP.get(name); result = handler(args) if handler else "ERROR: unavailable tool"
            ok = not str(result).startswith("ERROR") and "SYNTAX ERROR" not in str(result)
            ledger.append(f"{stage}:{name}: {str(result)[-500:]}")
            if stage == "inspect" and args.get("path"): run.inspected_files.append(args["path"])
            if stage == "edit": run.record_edit(args.get("path", ""), ok)
            if stage == "verify": run.record_verification(args.get("command", args.get("path", name)), str(result), ok)
            successful = successful and ok
            if run.state == "blocked": break
        if run.state == "blocked": break
        if stage == "inspect": run.advance("plan")
        elif stage == "plan":
            run.implementation_plan = content or "Model did not provide a plan."
            run.advance("edit")
        elif stage == "edit": run.advance("verify")
        elif stage == "verify":
            if successful and run.verification: run.advance("review_diff")
            else: run.advance("edit")
        elif stage == "review_diff":
            if successful: run.advance("complete")
            else: run.advance("edit")
        if run.transitions >= min(max_steps, 18) and run.state not in ("complete", "blocked"):
            run.advance("blocked", "configured coding transition limit reached")
    run.final_summary = content if run.state == "complete" else f"Blocked: {run.blocked_reason}"
    run.save()
    return json.dumps({"run_id": run.run_id, "state": run.state, "changed_files": run.changed_files,
                       "verification": run.verification, "summary": run.final_summary}, indent=2)
