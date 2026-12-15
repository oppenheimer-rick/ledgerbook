"""Context budgeting and compaction for the agent loop.

Two budgets matter:

* message count — cheap and predictable, but unrelated to the model's window;
* estimated tokens — approximate, but much closer to the real failure mode.

This module keeps the original message-count behavior and adds an optional
token budget via ``OPENAGENT_CONTEXT_TOKENS``. It also replaces the old
"archived N messages" placeholder with a compact summary of what was dropped.
"""
from __future__ import annotations

import json
import os
from collections import Counter
from typing import Any


def estimate_tokens(text: str) -> int:
    """Rough token estimate for English/code: about four characters per token."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def message_tokens(message: dict) -> int:
    parts = [str(message.get("role", "")), str(message.get("content") or "")]
    for call in message.get("tool_calls") or []:
        parts.append(json.dumps(call, ensure_ascii=False, default=str))
    return estimate_tokens("\n".join(parts))


def count_tokens(messages: list[dict]) -> int:
    return sum(message_tokens(message) for message in messages)


def compress_past_tools(
    history: list[dict],
    keep_last: int = 6,
    max_chars: int = 600,
) -> list[dict]:
    """Truncate old tool output while preserving recent turns."""
    if len(history) <= keep_last:
        return history

    compressed: list[dict] = []
    keep_intact_start_idx = len(history) - keep_last

    for index, message in enumerate(history):
        if index < 2 or index >= keep_intact_start_idx:
            compressed.append(message)
            continue

        copy = message.copy()
        role = copy.get("role")
        if role == "tool":
            content = copy.get("content", "")
            if len(content) > max_chars:
                copy["content"] = (
                    content[: max_chars - 100]
                    + f"\n... [TRUNCATED {len(content) - (max_chars - 100)} CHARS "
                    "OF OLD TOOL OUTPUT TO CONSERVE CONTEXT] ..."
                )
        elif role == "assistant" and copy.get("tool_calls"):
            # Keep the text answer, drop the old call payload.
            if copy.get("content"):
                copy.pop("tool_calls", None)
        compressed.append(copy)

    return compressed


def summarize_dropped(messages: list[dict]) -> str:
    """Build a compact, useful summary of archived turns."""
    tool_counts: Counter[str] = Counter()
    paths: list[str] = []
    notes: list[str] = []

    for message in messages:
        for call in message.get("tool_calls") or []:
            function = call.get("function", {})
            name = function.get("name") or "unknown"
            tool_counts[name] += 1
            raw_args = function.get("arguments") or "{}"
            try:
                args = json.loads(raw_args)
            except (TypeError, json.JSONDecodeError):
                args = {}
            if isinstance(args, dict):
                for key in ("path", "file", "cwd"):
                    value = args.get(key)
                    if isinstance(value, str) and value not in paths:
                        paths.append(value)

        if message.get("role") == "assistant" and message.get("content"):
            note = str(message["content"]).replace("\n", " ").strip()
            if note:
                notes.append(note[:180])

    lines = [f"Archived {len(messages)} earlier messages."]
    if tool_counts:
        lines.append(
            "Tools used: "
            + ", ".join(f"{name}×{count}" for name, count in tool_counts.most_common(8))
        )
    if paths:
        lines.append("Paths touched: " + ", ".join(paths[:12]))
    if notes:
        lines.append("Recent assistant notes: " + " | ".join(notes[-3:]))
    return "\n".join(lines)


def _token_budget() -> int:
    raw = os.environ.get("OPENAGENT_CONTEXT_TOKENS", "").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def manage_context(
    history: list[dict],
    limit: int = 80,
    token_budget: int | None = None,
) -> list[dict]:
    """Keep pinned context and recent turns; summarize the middle.

    Returns the original list when no compaction is needed. Callers should
    replace their history with the returned list when it is different.
    """
    original_history = history
    history = compress_past_tools(history)
    budget = _token_budget() if token_budget is None else max(0, token_budget)
    over_messages = len(history) > limit
    over_tokens = budget > 0 and count_tokens(history) > budget
    if not over_messages and not over_tokens:
        return history

    # Keep a small pinned header, but never let a tiny limit make the header
    # larger than the requested window.
    header_count = min(5, len(history), max(1, limit - 1))
    header = history[:header_count]

    footer_count = max(0, min(limit - header_count, len(history) - header_count))
    footer = history[-footer_count:] if footer_count else []
    dropped_end = len(history) - len(footer)
    # Summarize from the uncompressed copy so tool calls and paths are visible
    # even when old tool payloads were truncated for the model.
    dropped = original_history[header_count:dropped_end]

    # Token budget: trim the oldest footer messages first, never the header.
    if budget > 0:
        while footer and count_tokens(header + footer) > budget:
            footer.pop(0)
        dropped = original_history[header_count : len(history) - len(footer)]

    if not dropped:
        return history

    summary = summarize_dropped(dropped)
    notice = {
        "role": "system",
        "content": (
            f"... [{len(dropped)} messages archived for context efficiency] ...\n"
            f"{summary}\n"
            "SYSTEM NOTICE: Earlier turns were archived to prevent context overflow. "
            "If you need a specific detail, ask the user or use a retrieval tool."
        ),
    }
    return header + [notice] + footer
