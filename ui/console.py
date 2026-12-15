import os
import sys
import re
import shutil
import time
import threading

# ── ANSI / Terminal Colors ───────────────────────────────────────────────────
class C:
    """ANSI color codes — Claude-inspired Palette"""
    RST = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    ITAL = "\033[3m"
    UL = "\033[4m"
    
    RED = "\033[38;2;255;95;87m"
    GREEN = "\033[38;2;0;200;150m"
    YELLOW = "\033[38;2;255;190;0m"
    BLUE = "\033[38;2;121;182;242m"
    PURPLE = "\033[38;2;171;146;229m"
    CYAN = "\033[38;2;48;169;222m"
    ORANGE = "\033[38;2;242;176;158m"
    PINK = "\033[38;2;255;120;180m"
    GRAY = "\033[38;2;160;160;160m"
    WHITE = "\033[38;2;240;240;240m"
    BLACK = "\033[38;2;20;20;20m"

    BG_CYAN = "\033[48;2;48;169;222m"
    BG_GRAY = "\033[48;2;60;60;60m"
    BG_PURPLE = "\033[48;2;171;146;229m"
    BG_BLACK = "\033[48;2;20;20;20m"
    BG_RED = "\033[48;2;255;95;87m"

def co(color, text):
    return f"{color}{text}{C.RST}"

def bold(t):
    return co(C.BOLD, t)

def dim(t):
    return co(C.DIM + C.GRAY, t)

def terminal_width(default: int = 80) -> int:
    return max(40, shutil.get_terminal_size((default, 24)).columns)

def trunc(text: str, width: int) -> str:
    text = str(text)
    if len(text) <= width:
        return text
    return text[: max(0, width - 1)] + "…"

def visual_len(text: str) -> int:
    ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
    return len(ansi_escape.sub('', text))


def _compact_count(value) -> str:
    """Format known token counts for a compact terminal status line."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return "0"
    if value >= 1000:
        return f"{value / 1000:.1f}k".replace(".0k", "k")
    return str(max(0, value))


def pad_line(text: str, width: int = 80, bg: str = "") -> str:
    vlen = visual_len(text)
    padding = max(0, width - vlen)
    return bg + text + " " * padding + "\033[0m"

# ── Logos ────────────────────────────────────────────────────────────────────
LOGO_WIDE = r"""
┌───────────────────────────────────────────────────────────────┐
│                                                               │
│   ░░▒▒▓▓  █▀█ █▀█ █▀▀ █▄ █    ▄▀█ █▀▀ █▀▀ █▄ █ ▀█▀   ▓▓▒▒░░   │
│   ░░▒▒▓▓  █▄█ █▀▀ ██▄ █ ▀█    █▀█ █▄█ ██▄ █ ▀█  █    ▓▓▒▒░░   │
│                                                               │
│       local-first · privacy-first · intelligence-driven       │
│                                                               │
└───────────────────────────────────────────────────────────────┘
"""

LOGO_NARROW = r"""
┌────────────────────────────────────────────────────┐
│  ░▒▓ █▀█ █▀█ █▀▀ █▄ █ ▄▄ ▄▀█ █▀▀ █▀▀ █▄ █ ▀█▀ ▓▒░  │
│  ░▒▓ █▄█ █▀▀ ██▄ █ ▀█    █▀█ █▄█ ██▄ █ ▀█  █  ▓▒░  │
└────────────────────────────────────────────────────┘
"""

# ── Spinner ─────────────────────────────────────────────────────────────────
class Spinner:
    """Braille spinner — High frequency punchy"""
    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, label="Thinking"):
        self.label = label
        self._stop = threading.Event()
        self._alive = False

    def _run(self):
        i = 0
        while not self._stop.is_set():
            f = self.FRAMES[i % len(self.FRAMES)]
            sys.stdout.write(f"\r{co(C.CYAN, f)} {co(C.BOLD + C.WHITE, self.label)}   ")
            sys.stdout.flush()
            time.sleep(0.05)
            i += 1

    def start(self):
        # Disable spinner in --print / non-interactive mode or when stdout is piped
        if os.environ.get("OPENAGENT_NO_BANNER") == "1" or os.environ.get("OPENAGENT_PRINT") == "1":
            return
        if not sys.stdout.isatty():
            # Still allow spinner when explicitly forced, but avoid clutter in piped --print
            if os.environ.get("OPENAGENT_FORCE_SPINNER") != "1":
                return
        if self._alive:
            return
        self._alive = True
        self._stop.clear()
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self._stop.set()
        self._alive = False
        sys.stdout.write("\r" + " " * 60 + "\r")
        sys.stdout.flush()

# ── UI Primitives & Icons ───────────────────────────────────────────────────
TOOL_ICONS = {
    # Text-first glyphs render consistently in regular terminals and retain the
    # compact, editor-like feel of a CLI event stream.
    "outline_file": "▣",
    "read_file_section": "›",
    "write_file": "+",
    "patch_file": "~",
    "grep_codebase": "⌕",
    "graph_search": "◌",
    "search_web": "⌕",
    "run_bash": "❯",
    "run_python": "λ",
    "memory_load": "◈",
    "memory_save": "◇",
    "todo_read": "□",
    "todo_write": "□",
    "todo_update": "✓",
    "git_status": "⌘",
}


def tool_label(name: str) -> str:
    """Return the compact label used for a tool event."""
    return f"{TOOL_ICONS.get(name, '◇')} {name}"

def render_markdown_table(table_lines: list[str], max_width: int = None) -> str:
    """Render markdown table rows as a beautifully aligned Unicode box table."""
    if max_width is None:
        max_width = min(100, max(44, terminal_width() - 6))
    
    rows = []
    has_separator = False
    for line in table_lines:
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 2 and parts[0] == "":
            parts.pop(0)
        if len(parts) >= 1 and parts[-1] == "":
            parts.pop()
        if not parts:
            continue
        if all(re.match(r"^:?-+:?$", p) for p in parts):
            has_separator = True
            continue
        rows.append(parts)
        
    if not rows:
        return "\n".join(table_lines)
        
    num_cols = max(len(r) for r in rows)
    for r in rows:
        while len(r) < num_cols:
            r.append("")
            
    col_widths = [max(len(r[c]) for r in rows) for c in range(num_cols)]
    overhead = 1 + num_cols * 3
    avail_width = max_width - overhead
    
    if avail_width < num_cols * 5:
        avail_width = num_cols * 10
        
    total_natural = sum(col_widths)
    if total_natural > avail_width:
        import math
        scaled = []
        for w in col_widths:
            ratio = w / max(1, total_natural)
            scaled_w = max(6, int(avail_width * ratio))
            scaled.append(scaled_w)
        diff = avail_width - sum(scaled)
        if diff > 0:
            scaled[-1] += diff
        col_widths = scaled

    border_color = "\033[38;2;120;130;150m"
    header_color = "\033[1m\033[38;2;48;169;222m"
    cell_color = "\033[38;2;230;230;230m"
    rst = "\033[0m"

    import textwrap
    out = []
    top_border = f"  {border_color}╭─" + "─┬─".join("─" * w for w in col_widths) + f"─╮{rst}"
    mid_border = f"  {border_color}├─" + "─┼─".join("─" * w for w in col_widths) + f"─┤{rst}"
    bot_border = f"  {border_color}╰─" + "─┴─".join("─" * w for w in col_widths) + f"─╯{rst}"
    
    out.append(top_border)
    
    for r_idx, row in enumerate(rows):
        wrapped_cells = []
        for c_idx, cell in enumerate(row):
            w = col_widths[c_idx]
            lines = textwrap.wrap(cell, width=w) or [""]
            wrapped_cells.append(lines)
            
        max_lines = max(len(lines) for lines in wrapped_cells)
        is_header = (r_idx == 0 and (has_separator or len(rows) > 1))
        
        for line_idx in range(max_lines):
            line_parts = []
            for c_idx in range(num_cols):
                w = col_widths[c_idx]
                cell_lines = wrapped_cells[c_idx]
                text = cell_lines[line_idx] if line_idx < len(cell_lines) else ""
                formatted_text = text.ljust(w)
                if is_header:
                    line_parts.append(f"{header_color}{formatted_text}{rst}")
                else:
                    line_parts.append(f"{cell_color}{formatted_text}{rst}")
            
            row_str = f"  {border_color}│{rst} " + f" {border_color}│{rst} ".join(line_parts) + f" {border_color}│{rst}"
            out.append(row_str)
            
        if is_header:
            out.append(mid_border)
            
    out.append(bot_border)
    return "\n".join(out)


def render_code_box(code: str, lang: str = "", title: str = "", width: int = None, line_numbers: bool = True, max_preview: int = 12) -> str:
    """Render a compact editor-like code preview with an explicit expansion hint."""
    if width is None:
        width = min(100, max(52, terminal_width() - 4))
    rst = "\033[0m"
    
    code_stripped = str(code).strip("\n")
    if not code_stripped:
        return ""
    raw_lines = code_stripped.splitlines()
    total_lines = len(raw_lines)
    
    # Infer language from title path if not provided
    if not lang and title:
        ext = title.rsplit(".", 1)[-1].lower() if "." in title else ""
        ext_map = {
            "py": "python", "js": "javascript", "ts": "typescript", "jsx": "javascript",
            "tsx": "typescript", "html": "html", "css": "css", "json": "json",
            "sh": "bash", "bash": "bash", "rs": "rust", "go": "go", "c": "c",
            "cpp": "cpp", "h": "c", "hpp": "cpp", "md": "markdown", "sql": "sql"
        }
        lang = ext_map.get(ext, ext)
        
    # Syntax highlight
    try:
        from pygments import highlight
        from pygments.lexers import get_lexer_by_name, guess_lexer
        from pygments.formatters import Terminal256Formatter
        lexer = get_lexer_by_name(lang, stripall=True) if lang else guess_lexer(code_stripped)
        highlighted = highlight(code_stripped, lexer, Terminal256Formatter(style="monokai")).splitlines()
    except Exception:
        highlighted = raw_lines

    out = []
    tag = title if title else (f"code · {lang}" if lang else "code")
    border = "\033[38;2;80;85;100m"
    tag_style = "\033[1m\033[38;2;48;169;222m"
    meta = f"\033[38;2;140;145;160m{total_lines} lines\033[0m"
    gap = max(1, width - 6 - visual_len(tag) - visual_len(meta))
    out.append(f"  {border}╭─{rst}{tag_style}{tag}{rst}{' ' * gap}{meta}{border}─╮{rst}")
    
    display_lines = highlighted[:max_preview]
    gutter_width = len(str(min(total_lines, max_preview)))
    for i, line in enumerate(display_lines, 1):
        if line_numbers:
            gutter = f"\033[38;2;90;95;110m{i:>{max(2, gutter_width)}} │ \033[0m"
        else:
            gutter = "  "
        line_content = f"{gutter}{line}"
        padding = max(0, width - 6 - visual_len(line_content))
        out.append(f"  {border}│{rst} {line_content}{' ' * padding} {border}│{rst}")
        
    if total_lines > max_preview:
        more_msg = f"... {total_lines - max_preview} more lines"
        content = f"  \033[2m\033[38;2;130;130;130m{more_msg} · expand output to view{rst}"
        padding = max(0, width - 6 - visual_len(content))
        out.append(f"  {border}│{rst} {content}{' ' * padding} {border}│{rst}")

    out.append(f"  {border}╰{'─' * (width - 4)}╯{rst}")
    return "\n".join(out)


def _tool_result_lines(result, width: int, error: bool) -> list[str]:
    """Return a bounded, readable preview for a tool result."""
    result_lines = str(result).splitlines() or [""]
    try:
        import core.state
        preview_limit = len(result_lines) if getattr(core.state, "EXPAND_TOOL_OUTPUT", False) else 8
    except Exception:
        preview_limit = 8
    style = "\033[38;2;255;120;120m" if error else "\033[38;2;170;170;170m"
    lines = [f"{style}{trunc(line, width - 12)}\033[0m" for line in result_lines[:preview_limit]]
    if len(result_lines) > preview_limit:
        lines.append(f"\033[2m\033[38;2;130;130;130m… {len(result_lines) - preview_limit} more lines · expand output to view\033[0m")
    return lines


def _tool_result_summary(name: str, result, duration: float | None) -> str:
    """Describe the result that is about to become context for the next turn."""
    try:
        size = len(str(result).encode("utf-8"))
    except Exception:
        size = 0
    size_text = f"{size / 1024:.1f} KB" if size >= 1024 else f"{size} B"
    kind = "context" if name in {"search_web", "smart_search", "web_fetch", "scout_website"} else "output"
    parts = [f"{kind} {size_text}"]
    if duration is not None:
        parts.insert(0, f"{duration:.1f}s")
    return " · ".join(parts)


def _panel_row(content: str, width: int, border: str) -> str:
    """Pad a styled event-panel row without letting ANSI codes skew its width."""
    padding = max(0, width - 6 - visual_len(content))
    return f"  {border}│\033[0m {content}{' ' * padding} {border}│\033[0m"


def _panel_title(content: str, width: int, border: str) -> str:
    padding = max(1, width - 7 - visual_len(content))
    return f"  {border}╭─\033[0m {content} {'─' * padding}{border}╮\033[0m"


def ui_tool_call(name, args: dict, result=None, error=False, duration: float | None = None):
    """Render a tool event as a thin, terminal-native panel."""
    width = min(96, max(52, terminal_width() - 4))
    rst = "\033[0m"
    border = "\033[38;2;80;85;100m"
    status = "\033[1m\033[38;2;255;190;0m…\033[0m" if result is None else (
        "\033[1m\033[38;2;255;95;87m✗\033[0m" if error else "\033[1m\033[38;2;0;200;150m✓\033[0m"
    )
    summary = _tool_result_summary(name, result, duration) if result is not None else "running"

    # Code tools receive a dedicated editor panel; their result stays compact.
    if name == "write_file" and "content" in args:
        path = str(args.get("path", "file"))
        code = str(args.get("content", ""))
        print(render_code_box(code, title=f"{tool_label(name)} · {trunc(path, 36)}", width=width))
        if result is not None:
            print(f"  {status} {dim(summary)}  {dim(trunc(str(result), width - 8 - visual_len(summary)))}")
        return

    if name == "run_python" and "code" in args:
        code = str(args.get("code", ""))
        print(render_code_box(code, lang="python", title=tool_label(name), width=width))
        if result is not None:
            print(_panel_title(f"{status} \033[38;2;200;200;200m{summary}{rst}", width, border))
            for line in _tool_result_lines(result, width, error):
                print(_panel_row(f"  {line}", width, border))
            print(f"  {border}╰{'─' * (width - 4)}╯{rst}")
        return

    label = tool_label(name)
    label_style = "\033[1m\033[38;2;255;95;87m" if error else "\033[1m\033[38;2;48;169;222m"
    title = f"{label_style}{label}{rst}  {status} {dim(summary)}"
    print(_panel_title(title, width, border))

    # Arguments are shown as aligned editor fields instead of a JSON wall.
    for k, v in args.items():
        val = str(v)
        max_v = width - len(k) - 12
        if len(val) > max_v:
            val = trunc(val, max_v)
        print(_panel_row(f"  \033[38;2;171;146;229m{k:<12}\033[0m \033[38;2;230;230;230m{val}\033[0m", width, border))

    if result is not None:
        print(f"  {border}├{'─' * (width - 4)}┤{rst}")
        for line in _tool_result_lines(result, width, error):
            print(_panel_row(f"  {line}", width, border))

    print(f"  {border}╰{'─' * (width - 4)}╯{rst}")

def ui_header(title: str, subtitle: str = ""):
    width = min(92, terminal_width())
    print(
        f"\n{co(C.BOLD + C.WHITE, '── ' + title.upper() + ' ' + '─' * (width - len(title) - 5))}"
    )
    if subtitle:
        print(f"  {co(C.CYAN, '↪')} {co(C.WHITE, trunc(subtitle, width - 6))}")

def ui_error(text: str):
    print(f"\n{co(C.RED, '✖')} {co(C.RED + C.BOLD, 'ERROR:')} {co(C.WHITE, text)}")

def ui_info(text: str):
    print(f"  {co(C.BLUE, 'ℹ')} {dim(text)}")

def ui_token_usage(usage: dict, step: int):
    i = usage.get("prompt_tokens", 0)
    o = usage.get("completion_tokens", 0)
    print(dim(f"  ⚡ {_compact_count(i)} prompt · {_compact_count(o)} completion  provider-reported"))

def center_ansi(text: str, width: int) -> str:
    vlen = visual_len(text)
    pad = max(0, width - vlen)
    left_pad = pad // 2
    right_pad = pad - left_pad
    return " " * left_pad + text + " " * right_pad

def ui_banner():
    width = terminal_width()
    print("\n")
    logo = ""
    if width >= 65:
        logo = LOGO_WIDE
    elif width >= 54:
        logo = LOGO_NARROW
    else:
        # Fallback for very small terminals
        print(center_ansi(co(C.BOLD + C.WHITE, "=== open-agent ==="), width))
        print(center_ansi(co(C.CYAN, "local-first · privacy-first · intelligence-driven"), width))
        print("\n")
        return

    for line in logo.strip("\n").split("\n"):
        print(center_ansi(co(C.CYAN, line), width))
    print("\n")


# ── Static input box with solid grey background ──────────────────────────────
def ui_input_box(hint: str = "Type your message...  (Enter ↩ send • Esc+Enter newline • /help)"):
    """Print a static input box with solid grey background without outer border lines."""
    width = min(88, max(52, terminal_width() - 4))
    bg = "\033[48;2;38;40;46m"
    hint_clean = trunc(hint, width - 8)
    line = f"  \033[38;2;48;169;222m❯\033[0m \033[38;2;160;160;160m{hint_clean}\033[0m"
    print("  " + pad_line(line, width, bg))


def ui_status_box(model: str = "local", directory: str = "~", extra: str = ""):
    """Compact status line with solid grey background without outer border lines."""
    width = min(88, max(52, terminal_width() - 4))
    bg = "\033[48;2;32;34;38m"
    left = f"{model} · {directory}"
    if extra:
        left += f" · {extra}"
    left = trunc(left, width - 6)
    line = f"  \033[38;2;160;160;160m{left}\033[0m"
    print("  " + pad_line(line, width, bg))

# ── ConsoleRenderer ─────────────────────────────────────────────────────────
class ConsoleRenderer:
    """
    Append-only terminal renderer with live-streaming and markdown-lite support.
    """
    def __init__(self):
        self.spinner = None
        self.block_type = None
        self.in_bold = False
        self.in_code_block = False
        self._code_lines = []
        self._code_line_buf = ""
        self._code_lang = ""
        self._code_line_count = 0
        self.line_start = True
        self.header_level = 0
        self.usage = {}
        self.step = 0
        self._in_italic = False
        self._table_buffer_lines = []
        self._current_line_text = ""
        self._table_line_pending = False
        self._col = 2
        self._word_buf = ""
        self._last_usage_key = None
        self._tool_started_at = None
        self._queued_tool_name = None
        self._line_prefix = "  "
        self._prefix_pending = False

    def handle(self, event: dict):
        kind = event.get("type")
        if kind == "llm_start":
            # Respect --print / no-banner: never start spinner in piped mode
            if os.environ.get("OPENAGENT_NO_BANNER") == "1" or os.environ.get("OPENAGENT_PRINT") == "1":
                return
            self.spinner = Spinner(event.get("label", "Thinking…"))
            self.spinner.start()
        elif kind == "llm_first_output":
            self.stop_spinner()
        elif kind == "reasoning_delta":
            self.ensure_block("thinking")
            self.write_delta(event.get("text", ""))
        elif kind == "assistant_delta":
            self.ensure_block("assistant")
            self.write_delta(event.get("text", ""))
        elif kind == "assistant_done":
            self.usage = event.get("usage", {})
            # Usage belongs to the completed model response, never to the
            # transition between thought, text, and a tool call.
            self.finish_block(show_usage=True)
        elif kind == "tool_call_queued":
            self.finish_block()
            self._queued_tool_name = event.get("name")
            self._tool_started_at = time.monotonic()
        elif kind == "tool_call_delta":
            delta_name = event.get("name", "")
            delta_args = event.get("arguments", "")

            self.current_tool_name = getattr(self, "current_tool_name", "") + delta_name
            self.current_tool_args = getattr(self, "current_tool_args", "") + delta_args

            if not getattr(self, "_tool_streaming_announced", False) and self.current_tool_name:
                self._tool_streaming_announced = True
                # The completed event panel below is clearer than showing a
                # partial tool name and then repeating it a moment later.
                self.finish_block()

        elif kind == "tool_call_result":
            self.current_tool_name = ""
            self.current_tool_args = ""
            self._tool_streaming_announced = False
            self.finish_block()
            name = event.get("name", "tool")
            duration = None
            if name == self._queued_tool_name and self._tool_started_at is not None:
                duration = max(0.0, time.monotonic() - self._tool_started_at)
            self._queued_tool_name = None
            self._tool_started_at = None
            ui_tool_call(
                name,
                event.get("args", {}),
                event.get("result"),
                event.get("error", False),
                duration=duration,
            )
        elif kind == "usage":
            self.usage = event.get("usage", {})
            self.step = event.get("step", 0)
        elif kind == "error":
            self.stop_spinner()
            ui_error(event.get("message", "Unknown error"))

    def stop_spinner(self):
        if self.spinner:
            self.spinner.stop()
            self.spinner = None

    def ensure_block(self, btype: str):
        if self.block_type == btype:
            return
        self.finish_block()
        self.block_type = btype
        if btype == "thinking":
            sys.stdout.write(f"{dim('  ┆ thinking')}\n  {co(C.GRAY, '│ ')}")
            self._line_prefix = "  │ "
        else:
            # Assistant prose needs no repeated label: it is the default
            # event in the stream, while tools and thought are explicitly marked.
            sys.stdout.write("  ")
            self._line_prefix = "  "
        self._prefix_pending = False
        self.line_start = True
        self._col = 2
        self._word_buf = ""
        sys.stdout.flush()

    @staticmethod
    def _is_table_line(line: str) -> bool:
        s = line.strip()
        if not s:
            return False
        if s.startswith("|") and (s.endswith("|") or s.count("|") >= 2):
            return True
        if s.count("|") >= 2 and ("---" in s or re.search(r"\w+\s*\|\s*\w+", s)):
            return True
        return False

    def _flush_table_buffer(self):
        if self._table_buffer_lines:
            rendered = render_markdown_table(self._table_buffer_lines)
            sys.stdout.write(f"\n{rendered}\n")
            if self.block_type == "assistant":
                sys.stdout.write("  ")
            self._col = 2
            sys.stdout.flush()
            self._table_buffer_lines = []

    def finish_block(self, show_usage: bool = False):
        self.stop_spinner()
        if self._word_buf:
            sys.stdout.write(self._word_buf)
            self._word_buf = ""
        if self._current_line_text:
            if self._is_table_line(self._current_line_text):
                self._table_buffer_lines.append(self._current_line_text)
            else:
                self._flush_table_buffer()
            self._current_line_text = ""
        self._flush_table_buffer()
        if self.block_type:
            i = self.usage.get("prompt_tokens", 0)
            o = self.usage.get("completion_tokens", 0)
            usage_key = (self.step, i, o)
            if show_usage and (i or o) and usage_key != self._last_usage_key:
                self._last_usage_key = usage_key
                if not self.line_start:
                    sys.stdout.write("\n")
                sys.stdout.write(
                    dim(f"  └─ ⚡ {_compact_count(i)} prompt · {_compact_count(o)} completion  provider-reported")
                )
                sys.stdout.write("\n")
                self.line_start = True
            elif not self.line_start:
                sys.stdout.write("\n")
                self.line_start = True
            self.block_type = None
            self.in_code_block = False
        self._col = 2
        sys.stdout.flush()

    @staticmethod
    def _highlight_code(code: str, lang: str) -> str:
        if not code.strip():
            return ""
        try:
            from pygments import highlight
            from pygments.lexers import get_lexer_by_name, guess_lexer
            from pygments.formatters import Terminal256Formatter

            if lang:
                try:
                    lexer = get_lexer_by_name(lang, stripall=True)
                except Exception:
                    lexer = guess_lexer(code)
            else:
                lexer = guess_lexer(code)

            code = code.rstrip("\n")
            return highlight(code, lexer, Terminal256Formatter(style="monokai"))
        except ImportError:
            return co(C.GRAY, code)
        except Exception:
            return co(C.GRAY, code)

    def write_delta(self, text: str):
        term_width = terminal_width()
        i = 0
        while i < len(text):
            char = text[i]
            if char == "\n":
                if self._word_buf:
                    if self._col + visual_len(self._word_buf) >= term_width - 2:
                        sys.stdout.write("\n  ")
                        self._col = 2
                    sys.stdout.write(self._word_buf)
                    self._word_buf = ""

                if self._table_line_pending or self._is_table_line(self._current_line_text):
                    self._table_buffer_lines.append(self._current_line_text)
                    self._current_line_text = ""
                    self._table_line_pending = False
                else:
                    self._flush_table_buffer()
                    sys.stdout.write(C.RST + "\n")
                    if self.block_type in ("assistant", "thinking"):
                        self._prefix_pending = True
                    self._current_line_text = ""

                self.line_start = True
                self._col = 2
                self.header_level = 0
                self.in_bold = False
                self._in_italic = False
                if self.in_code_block:
                    self._code_lines.append(self._code_line_buf)
                    self._code_line_buf = ""
                    self._code_line_count += 1
                i += 1
                sys.stdout.flush()
                continue

            if char == "`" and i + 2 < len(text) and text[i : i + 3] == "```":
                if self._word_buf:
                    sys.stdout.write(self._word_buf)
                    self._word_buf = ""
                self._flush_table_buffer()
                if not self.in_code_block:
                    self.in_code_block = True
                    self._code_lang = ""
                    self._code_lines = []
                    self._code_line_count = 0
                    i += 3
                    rest = text[i:]
                    eol = rest.find("\n")
                    if eol >= 0:
                        self._code_lang = rest[:eol].strip()
                        i += eol + 1
                    elif rest:
                        self._code_lang = rest.strip()
                        i = len(text)
                    sys.stdout.write(co(C.GRAY, f"```{self._code_lang}\n"))
                    self._code_line_count += 1
                else:
                    self.in_code_block = False
                    i += 3
                    
                    code_lines = self._code_lines.copy()
                    lang = self._code_lang
                    
                    KNOWN_LANGS = {
                        "python", "py", "javascript", "js", "typescript", "ts",
                        "bash", "sh", "html", "css", "json", "yaml", "yml",
                        "sql", "c", "cpp", "rust", "rs", "go", "java", "ruby", "rb"
                    }
                    if code_lines:
                        first_val = code_lines[0].strip().lower()
                        if first_val in KNOWN_LANGS:
                            if not lang or lang.lower() == first_val:
                                lang = first_val
                                code_lines.pop(0)
                                
                    width = min(100, max(52, term_width - 4))
                    highlighted_box = render_code_box(
                        "\n".join(code_lines).rstrip(),
                        lang=lang,
                        width=width,
                        line_numbers=True,
                    )
                    
                    lines_up = self._code_line_count + 1
                    for _ in range(lines_up):
                        sys.stdout.write("\033[F\033[K")
                    sys.stdout.write(highlighted_box + "\n")
                    
                    self._code_lines = []
                    self._code_lang = ""
                    self._code_line_count = 0
                self._col = 2
                sys.stdout.flush()
                continue

            if self._prefix_pending and char != "\n":
                sys.stdout.write(self._line_prefix)
                self._col = visual_len(self._line_prefix)
                self._prefix_pending = False

            self._current_line_text += char

            if self.line_start and char == "|":
                self._table_line_pending = True

            if not self._table_line_pending and not self._table_buffer_lines:
                if not self.in_code_block and self.line_start and char == "#":
                    count = 0
                    while i < len(text) and text[i] == "#":
                        count += 1
                        i += 1
                    self.header_level = count
                    self._word_buf += co(C.BOLD + C.CYAN, "#" * count)
                    continue

                if (
                    not self.in_code_block
                    and char == "*"
                    and i + 1 < len(text)
                    and text[i + 1] == "*"
                ):
                    self.in_bold = not self.in_bold
                    i += 2
                    continue

                if not self.in_code_block and self.line_start:
                    if char in ("-", "*") and i + 1 < len(text) and text[i + 1] == " ":
                        self._word_buf += C.CYAN + "• " + C.WHITE
                        i += 2
                        self.line_start = False
                        continue
                    if char.isdigit() and i + 2 < len(text) and text[i+1:i+3] == ". ":
                        self._word_buf += C.YELLOW + char + ". " + C.WHITE
                        i += 3
                        self.line_start = False
                        continue
                    if char == ">" and i + 1 < len(text) and text[i + 1] == " ":
                        self._word_buf += C.DIM + C.CYAN + "│ " + C.WHITE
                        i += 2
                        self.line_start = False
                        continue
                    if (
                        char in ("-", "*", "_")
                        and i + 2 < len(text)
                        and text[i + 1] == char
                        and text[i + 2] == char
                    ):
                        while i < len(text) and text[i] != "\n":
                            i += 1
                        sys.stdout.write(dim("─" * (min(92, 60))))
                        self.line_start = False
                        sys.stdout.flush()
                        continue

                if (
                    not self.in_code_block
                    and char == "*"
                    and not self.line_start
                    and not (i + 1 < len(text) and text[i + 1] == "*")
                    and not (
                        i > 0
                        and text[i - 1] == "*"
                        and i + 1 < len(text)
                        and text[i + 1] != "*"
                    )
                ):
                    self._in_italic = not self._in_italic
                    i += 1
                    continue

                if char == " ":
                    if self._word_buf:
                        if self._col + visual_len(self._word_buf) >= term_width - 2:
                            sys.stdout.write("\n  ")
                            self._col = 2
                        sys.stdout.write(self._word_buf + " ")
                        self._col += visual_len(self._word_buf) + 1
                        self._word_buf = ""
                    else:
                        sys.stdout.write(" ")
                        self._col += 1
                    i += 1
                    continue

                if char != " " and self.line_start:
                    self.line_start = False

                style = C.WHITE
                if self.in_code_block:
                    style = C.GRAY
                elif self.block_type == "thinking":
                    style = C.DIM + C.GRAY
                elif self._in_italic:
                    style = C.DIM + C.WHITE
                elif self.header_level > 0:
                    style = C.BOLD + (C.PURPLE if self.header_level == 2 else C.YELLOW)
                elif self.in_bold:
                    style = C.BOLD + C.WHITE

                if self.in_code_block:
                    self._code_line_buf += char
                    sys.stdout.write(style + char)
                    self._col += 1
                else:
                    self._word_buf += style + char

            i += 1
        sys.stdout.flush()
