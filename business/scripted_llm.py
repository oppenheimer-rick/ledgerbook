"""A deterministic scripted model for the real GenericAgentLoop.

This is not a second agent implementation.  It is an ``llm_call`` with exactly
the same contract as the live provider: inspect messages/tools, return an
assistant message (possibly with tool calls), a finish reason and usage.  It
makes the visual demo and tests reproducible without touching the local model
server.  Every number in the final answer is read from a tool result.
"""
from __future__ import annotations

import json
import re
from typing import Any


def _call(name: str, arguments: dict, call_id: str) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _assistant(content: str | None = None, calls: list[dict] | None = None) -> dict:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return message


def _called(messages: list[dict]) -> set[str]:
    names: set[str] = set()
    for message in messages:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                names.add(call.get("function", {}).get("name", ""))
    return names


def _results(messages: list[dict]) -> dict[str, Any]:
    """Map tool name -> latest parsed result, using tool_call_id linkage."""
    id_to_name: dict[str, str] = {}
    for message in messages:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                id_to_name[call.get("id", "")] = call.get("function", {}).get("name", "")
    out: dict[str, Any] = {}
    for message in messages:
        if message.get("role") != "tool":
            continue
        name = id_to_name.get(message.get("tool_call_id", ""), "")
        if not name:
            continue
        content = message.get("content") or ""
        try:
            out[name] = json.loads(content)
        except ValueError:
            out[name] = {"_raw": content}
    return out


def _money(value) -> str:
    try:
        return f"₹{float(value):,.2f}"
    except (TypeError, ValueError):
        return str(value)


class ScriptedLLM:
    """Deterministic ``llm_call`` compatible with ``GenericAgentLoop``."""

    def __call__(self, messages: list[dict], tools: list[dict], renderer: Any = None):
        task = next((m.get("content") or "" for m in messages if m.get("role") == "user"), "")
        lowered = task.lower()
        called = _called(messages)
        results = _results(messages)
        step = len([m for m in messages if m.get("role") == "assistant"]) + 1

        if not called:
            calls = [
                _call("ledger_summary", {}, f"script_{step}_summary"),
                _call("due_installments", {"days_ahead": 7, "scope": "all"},
                      f"script_{step}_due"),
            ]
            return _assistant(calls=calls), "tool_calls", {}

        wants_reminder = bool(re.search(r"\b(remind\w*|notif\w*|chase|follow[- ]?up|send)\b", lowered))
        wants_payment = bool(re.search(r"\b(propose|prepare|record)\b.*\b(payment|pay)\b", lowered))
        if "propose_reminder_campaign" not in called and "propose_payment" not in called:
            if wants_reminder:
                if re.search(r"\b(overdue|late|chase|collect)\b", lowered):
                    scope = "overdue"
                elif re.search(r"\b(upcoming|due soon)\b", lowered):
                    scope = "upcoming"
                else:
                    scope = "all"
                match = re.search(r"(\d+)\s*days?", lowered)
                days = max(0, min(90, int(match.group(1)))) if match else 7
                scheduled = bool(re.search(r"\b(schedul\w*|day before|in advance)\b", lowered))
                call = _call("propose_reminder_campaign",
                             {"days_ahead": days, "scope": scope,
                              "scheduled": scheduled,
                              "reason": task.strip()[:180]},
                             f"script_{step}_proposal")
                return _assistant(calls=[call]), "tool_calls", {}
            if wants_payment:
                loan = re.search(r"loan\s*#?\s*(\d+)", lowered)
                amount = re.search(r"(?:₹|rs\.?|inr)?\s*(\d+(?:\.\d{1,2})?)", lowered)
                if loan and amount:
                    call = _call("propose_payment",
                                 {"loan_id": int(loan.group(1)), "amount": float(amount.group(1)),
                                  "method": "upi", "reason": task.strip()[:180]},
                                 f"script_{step}_payment")
                    return _assistant(calls=[call]), "tool_calls", {}

        return _assistant(content=self._final(lowered, results)), "stop", {}

    def _final(self, lowered: str, results: dict[str, Any]) -> str:
        summary = results.get("ledger_summary") if isinstance(results.get("ledger_summary"), dict) else {}
        due = results.get("due_installments") if isinstance(results.get("due_installments"), dict) else {}
        rows = due.get("rows") if isinstance(due.get("rows"), list) else []
        overdue = [r for r in rows if isinstance(r, dict) and r.get("state") == "overdue"]
        lines: list[str] = []

        if summary:
            lines.append(
                f"As of {summary.get('as_of', 'the business date')}, "
                f"{summary.get('overdue_instalments', 0)} instalments are overdue "
                f"({_money(summary.get('overdue_amount', 0))}), and "
                f"{summary.get('due_instalments', 0)} more are due within the horizon "
                f"({_money(summary.get('due_within_horizon', 0))})."
            )
        if overdue:
            lines.append("")
            lines.append("Most urgent overdue accounts:")
            for row in overdue[:3]:
                lines.append(
                    f"- {row.get('customer', 'Customer')} — loan #{row.get('loan_id')}, "
                    f"instalment #{row.get('seq')}, {_money(row.get('amount', 0))} outstanding, "
                    f"due {row.get('due_date')} ({row.get('days_overdue', 0)} days overdue)."
                )
        elif rows:
            lines.append("")
            lines.append("No instalments are past the grace period; the list contains due-soon items only.")
        elif "due_installments" in results:
            lines.append("")
            lines.append("There are no unpaid instalments in the requested collection window.")

        proposal = results.get("propose_reminder_campaign") or results.get("propose_payment")
        if isinstance(proposal, dict):
            lines.append("")
            if proposal.get("proposal_id"):
                lines.append(
                    f"Proposal #{proposal['proposal_id']} is waiting for approval: "
                    f"{proposal.get('summary', 'agent action')}. Nothing has been sent or recorded yet."
                )
            elif proposal.get("error"):
                lines.append(f"The proposal could not be prepared: {proposal['error']}")
        if not summary and "ledger_summary" not in results:
            lines.append("I could not read the ledger, so I will not guess at any figures.")
        return "\n".join(lines).strip()


def scripted_llm() -> ScriptedLLM:
    return ScriptedLLM()
