"""Controller-owned coding workflow.

This module deliberately keeps coding state out of the chat globals.  The model
can suggest actions, but only this controller can advance a run.
"""
from __future__ import annotations

import json
import os
import subprocess
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

STAGES = ("inspect", "plan", "edit", "verify", "review_diff", "complete", "blocked")
NEXT = {
    "inspect": {"plan", "blocked"}, "plan": {"edit", "blocked"},
    "edit": {"verify", "blocked"}, "verify": {"edit", "review_diff", "blocked"},
    "review_diff": {"complete", "edit", "blocked"}, "complete": set(), "blocked": set(),
}
STAGE_TOOLS = {
    "inspect": {"outline_file", "count_lines", "find_files", "grep_codebase", "read_file_section", "git_status", "get_git_diff"},
    "plan": set(),
    "edit": {"read_file_section", "write_file", "patch_file", "append_file_chunk", "insert_lines", "replace_lines"},
    "verify": {"verify_syntax", "run_test_command", "read_file_section", "outline_file", "count_lines", "git_status"},
    "review_diff": {"get_git_diff", "read_file_section", "git_status", "outline_file", "count_lines", "grep_codebase"},
    "complete": set(),
}

@dataclass
class CodingRun:
    task: str
    run_id: str = field(default_factory=lambda: "code_" + uuid.uuid4().hex[:12])
    state: str = "inspect"
    inspected_files: list[str] = field(default_factory=list)
    implementation_plan: str = ""
    changed_files: list[str] = field(default_factory=list)
    commands: list[dict] = field(default_factory=list)
    verification: list[dict] = field(default_factory=list)
    retries: dict[str, int] = field(default_factory=dict)
    transitions: int = 0
    final_summary: str = ""
    blocked_reason: str = ""
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    def advance(self, target: str, reason: str = "") -> None:
        if self.transitions >= 18:
            self.state = "blocked"; self.blocked_reason = "maximum of 18 state transitions reached"; return
        if target not in NEXT.get(self.state, set()):
            raise ValueError(f"invalid coding transition: {self.state} -> {target}")
        if target == "complete" and (not self.verification or self.verification[-1].get("ok") is not True):
            raise ValueError("cannot complete without successful verification")
        self.state = target; self.transitions += 1
        if target == "blocked": self.blocked_reason = reason or "controller blocked the run"

    def record_edit(self, path: str, ok: bool) -> None:
        if ok and path and path not in self.changed_files: self.changed_files.append(path)
        if not ok:
            self.retries[path] = self.retries.get(path, 0) + 1
            if self.retries[path] >= 2: self.advance("blocked", f"two failed edit attempts for {path}")

    def record_verification(self, command: str, output: str, ok: bool) -> None:
        row = {"command": command, "output": output[-4000:], "ok": ok}
        self.commands.append(row); self.verification.append(row)
        if not ok and sum(not x["ok"] for x in self.verification) >= 2:
            self.advance("blocked", "two verify/fix cycles failed")

    def status(self) -> dict: return asdict(self)

    def save(self, base: Path | None = None) -> Path:
        base = base or (Path(os.environ.get("OPENAGENT_HOME", str(Path.home() / ".openagent"))) / "coding-runs")
        base.mkdir(parents=True, exist_ok=True)
        path = base / f"{self.run_id}.json"; path.write_text(json.dumps(self.status(), indent=2), encoding="utf-8"); return path

def run_test_command(command: str, cwd: str = ".", timeout: int = 60) -> str:
    """Run a bounded test command; intentionally not a general-purpose shell."""
    allowed = ("pytest", "python -m", "python3 -m", "node ", "npm test", "npm run test", "make test")
    if not command.strip().startswith(allowed): return "ERROR: only test/syntax commands are permitted in coding verification"
    try:
        r = subprocess.run(command, shell=True, cwd=cwd, timeout=min(max(int(timeout), 1), 120), capture_output=True, text=True)
        out = (r.stdout + r.stderr).strip() or "(no output)"
        return ("OK\n" if r.returncode == 0 else "ERROR\n") + out
    except subprocess.TimeoutExpired: return "ERROR: test command timed out"

def coding_status(run_id: str) -> dict | None:
    path = Path(os.environ.get("OPENAGENT_HOME", str(Path.home() / ".openagent"))) / "coding-runs" / f"{run_id}.json"
    return json.loads(path.read_text()) if path.exists() else None
