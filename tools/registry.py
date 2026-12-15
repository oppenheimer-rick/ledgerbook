import json
import os
import re
import subprocess
import shutil
import importlib.util
import sys
from pathlib import Path
import tools.builtin as builtin
from tools.builtin import PYTHON_TIMEOUT
from tools.schema import validate_tool_schema

# Tool results buffer
_tool_results_buffer = []

def tool_result_clear():
    global _tool_results_buffer
    _tool_results_buffer = []

def tool_result_append(name: str, args: dict, result, error: bool):
    global _tool_results_buffer
    _tool_results_buffer.append(
        {"name": name, "args": args, "result": result, "error": error}
    )
    try:
        import urllib.request
        import json
        payload = json.dumps({
            "toolName": name,
            "status": f"calling tool: {name}",
            "step": 3,
            "stepName": "Tool Execution"
        }).encode('utf-8')
        req = urllib.request.Request(
            "http://localhost:8082/api/agent_event",
            data=payload,
            headers={"Content-Type": "application/json"}
        )
        urllib.request.urlopen(req, timeout=0.5)
    except Exception:
        pass

def tool_result_show(index: int = -1):
    global _tool_results_buffer
    if not _tool_results_buffer:
        return "No tools executed yet."
    if index >= len(_tool_results_buffer) or index < -len(_tool_results_buffer):
        return f"Index {index} out of range (total {len(_tool_results_buffer)})."
    item = _tool_results_buffer[index]
    status = "ERROR" if item["error"] else "SUCCESS"
    return (
        f"--- TOOL RESULT #{index} ({status}) ---\n"
        f"Tool: {item['name']}\n"
        f"Args: {json.dumps(item['args'], indent=2)}\n"
        f"Output:\n{item['result']}"
    )

def show_tool_history():
    global _tool_results_buffer
    if not _tool_results_buffer:
        return "No tools executed in this session."
    lines = ["--- TOOL EXECUTION HISTORY ---"]
    for i, item in enumerate(_tool_results_buffer):
        status = "✖" if item["error"] else "✓"
        lines.append(f"  #{i:<2} {status} {item['name']}")
    return "\n".join(lines)

MAX_DYNAMIC_TOOL_BYTES = 64 * 1024
MAX_DYNAMIC_TOOLS = 5


def _dynamic_tool_dir() -> Path:
    """Directory for local dynamic tools. Override for tests or isolation."""
    return Path(
        os.environ.get("OPENAGENT_DYNAMIC_TOOLS_DIR", "dynamic_tools")
    ).expanduser().resolve()


def _dynamic_tool_allowlist() -> set[str]:
    """Return the explicit allowlist. Empty means dynamic tools are disabled."""
    raw = os.environ.get("OPENAGENT_DYNAMIC_TOOLS", "").strip()
    if not raw:
        return set()
    return {item.strip() for item in raw.split(",") if item.strip()}


def _safe_import_module(name: str, py_path: Path, root: Path | None = None):
    """Import a Python module from a file inside the dynamic-tools directory.

    This deliberately does **not** install dependencies. A missing import is a
    human decision, not something the model gets to trigger automatically.
    """
    import importlib.util
    import sys

    py_path = Path(py_path).resolve()
    root = (Path(root) if root is not None else _dynamic_tool_dir()).resolve()
    if py_path != root and root not in py_path.parents:
        raise ValueError(f"refusing to import outside {root}: {py_path}")
    if not py_path.is_file():
        raise FileNotFoundError(f"dynamic tool file not found: {py_path}")

    module_name = f"_openagent_dynamic_{name}"
    spec = importlib.util.spec_from_file_location(module_name, str(py_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot create import spec for {py_path}")

    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(py_path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        if str(py_path.parent) in sys.path:
            sys.path.remove(str(py_path.parent))
    return module


def _tool_schema_name(schema: dict) -> str:
    if not isinstance(schema, dict):
        return ""
    function = schema.get("function", schema)
    return function.get("name", "") if isinstance(function, dict) else ""


def load_dynamic_tools(
    max_tools: int = MAX_DYNAMIC_TOOLS,
    *,
    tools: list | None = None,
    tool_map: dict | None = None,
) -> list[str]:
    """Load explicitly allowlisted tools from ``dynamic_tools/``.

    Safety properties:
    - disabled unless ``OPENAGENT_DYNAMIC_TOOLS`` names the tools (or ``*``);
    - capped at five tools;
    - schema validated before import;
    - file size capped;
    - imports confined to the dynamic-tools directory;
    - missing dependencies are reported, never installed automatically.

    Returns the names that were loaded.
    """
    import json

    target_tools = TOOLS if tools is None else tools
    target_map = TOOL_MAP if tool_map is None else tool_map
    allowlist = _dynamic_tool_allowlist()
    if not allowlist:
        return []

    dynamic_dir = _dynamic_tool_dir()
    if not dynamic_dir.is_dir():
        return []

    max_tools = max(0, min(int(max_tools), MAX_DYNAMIC_TOOLS))
    json_files = sorted(
        dynamic_dir.glob("*.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if "*" not in allowlist:
        json_files = [path for path in json_files if path.stem in allowlist]

    loaded: list[str] = []
    for json_path in json_files[:max_tools]:
        name = json_path.stem
        if not re.match(r"^[A-Za-z0-9_]+$", name):
            print(f"  ⚠ Skipping dynamic tool with unsafe name: {name!r}")
            continue
        if any(_tool_schema_name(schema) == name for schema in target_tools) or name in target_map:
            continue

        py_path = dynamic_dir / f"{name}.py"
        if json_path.is_symlink() or py_path.is_symlink():
            print(f"  ⚠ Skipping symlinked dynamic tool: {name!r}")
            continue
        if not py_path.is_file():
            print(f"  ⚠ Dynamic tool {name!r} has a schema but no {name}.py")
            continue

        try:
            if json_path.stat().st_size > MAX_DYNAMIC_TOOL_BYTES:
                raise ValueError(f"{json_path.name} exceeds {MAX_DYNAMIC_TOOL_BYTES} bytes")
            if py_path.stat().st_size > MAX_DYNAMIC_TOOL_BYTES:
                raise ValueError(f"{py_path.name} exceeds {MAX_DYNAMIC_TOOL_BYTES} bytes")

            schema = json.loads(json_path.read_text(encoding="utf-8"))
            schema_error = validate_tool_schema(schema, expected_name=name)
            if schema_error:
                raise ValueError(schema_error)

            module = _safe_import_module(name, py_path, root=dynamic_dir)
            func = getattr(module, name, None) or getattr(module, "run", None)
            if not callable(func):
                raise ValueError(
                    f"{name}.py must define a callable named {name!r} or 'run'"
                )

            target_tools.append(schema)
            target_map[name] = lambda args, fn=func: fn(**args)
            loaded.append(name)
        except ModuleNotFoundError as exc:
            print(
                f"  ⚠ Dynamic tool {name!r} needs missing dependency "
                f"{exc.name!r}; install it manually before enabling the tool."
            )
        except Exception as exc:
            print(f"  ⚠ Failed to load dynamic tool {name!r}: {exc}")

    return loaded


def synthesize_tool(
    name: str,
    description: str,
    parameters: dict,
    code: str,
    language: str = "python",
    *,
    tools: list | None = None,
    tool_map: dict | None = None,
) -> str:
    """Synthesize a tool locally, validate it, and optionally register it.

    Disabled unless ``OPENAGENT_ALLOW_TOOL_SYNTHESIS=1``. No dependencies are
    installed automatically, and an existing tool name is never overwritten.
    """
    import json
    import subprocess
    import shutil

    if os.environ.get("OPENAGENT_ALLOW_TOOL_SYNTHESIS", "0") != "1":
        return (
            "ERROR: tool synthesis is disabled. "
            "Set OPENAGENT_ALLOW_TOOL_SYNTHESIS=1 only after reviewing this code path."
        )

    if not re.match(r"^[A-Za-z0-9_]+$", name):
        return "ERROR: Tool name must contain only letters, numbers, and underscores."

    language = language.lower().strip()
    if language not in ("python", "go", "cpp", "c"):
        return f"ERROR: Unsupported language '{language}'. Supported: python, go, cpp, c."
    if not isinstance(code, str) or not code.strip():
        return "ERROR: code must be a non-empty string."
    if len(code.encode("utf-8")) > MAX_DYNAMIC_TOOL_BYTES:
        return f"ERROR: code exceeds {MAX_DYNAMIC_TOOL_BYTES} bytes."

    schema = {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters,
        },
    }
    schema_error = validate_tool_schema(schema, expected_name=name)
    if schema_error:
        return f"ERROR: invalid tool schema: {schema_error}"

    target_tools = TOOLS if tools is None else tools
    target_map = TOOL_MAP if tool_map is None else tool_map
    if any(_tool_schema_name(item) == name for item in target_tools) or name in target_map:
        return f"ERROR: tool {name!r} already exists; choose a new name."

    dynamic_dir = _dynamic_tool_dir()
    dynamic_dir.mkdir(parents=True, exist_ok=True)
    py_path = dynamic_dir / f"{name}.py"
    json_path = dynamic_dir / f"{name}.json"
    if py_path.exists() or json_path.exists():
        return f"ERROR: dynamic tool {name!r} already exists on disk; choose a new name."
    created: list[Path] = []

    def cleanup() -> None:
        for path in created:
            path.unlink(missing_ok=True)

    try:
        if language == "python":
            py_path.write_text(code, encoding="utf-8")
            created.append(py_path)
        else:
            binary_path = dynamic_dir / name
            extension = {"go": "go", "cpp": "cpp", "c": "c"}[language]
            source_path = dynamic_dir / f"{name}.{extension}"
            source_path.write_text(code, encoding="utf-8")
            created.append(source_path)

            if language == "go":
                if not shutil.which("go"):
                    cleanup()
                    return "ERROR: Go compiler ('go') is not installed on the system."
                comp = subprocess.run(
                    ["go", "build", "-o", str(binary_path), str(source_path)],
                    capture_output=True,
                    text=True,
                )
                if comp.returncode != 0:
                    cleanup()
                    return f"ERROR: Go compilation failed:\n{comp.stderr}"
            elif language == "cpp":
                if not shutil.which("g++"):
                    cleanup()
                    return "ERROR: C++ compiler ('g++') is not installed on the system."
                comp = subprocess.run(
                    ["g++", "-O3", "-std=c++17", "-o", str(binary_path), str(source_path)],
                    capture_output=True,
                    text=True,
                )
                if comp.returncode != 0:
                    cleanup()
                    return f"ERROR: C++ compilation failed:\n{comp.stderr}"
            elif language == "c":
                if not shutil.which("gcc"):
                    cleanup()
                    return "ERROR: C compiler ('gcc') is not installed on the system."
                comp = subprocess.run(
                    ["gcc", "-O3", "-o", str(binary_path), str(source_path)],
                    capture_output=True,
                    text=True,
                )
                if comp.returncode != 0:
                    cleanup()
                    return f"ERROR: C compilation failed:\n{comp.stderr}"

            wrapper_code = f'''import subprocess
import json
from pathlib import Path

def run(**kwargs):
    binary_path = Path(__file__).parent / "{name}"
    args_json = json.dumps(kwargs)
    try:
        res = subprocess.run(
            [str(binary_path)],
            input=args_json,
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()
    except subprocess.CalledProcessError as exc:
        return f"ERROR executing binary: {{exc.stderr.strip() or exc}}"
'''
            py_path.write_text(wrapper_code, encoding="utf-8")
            created.append(py_path)
            created.append(binary_path)

        json_path.write_text(json.dumps(schema, indent=2), encoding="utf-8")
        created.append(json_path)

        module = _safe_import_module(name, py_path, root=dynamic_dir)
        func = getattr(module, name, None) or getattr(module, "run", None)
        if not callable(func):
            cleanup()
            return (
                f"ERROR: The generated code must define a callable named "
                f"'{name}' or 'run' as the entrypoint."
            )

        target_tools.append(schema)
        target_map[name] = lambda args, fn=func: fn(**args)
        return (
            f"SUCCESS: Tool '{name}' ({language.upper()}) was synthesized, "
            f"validated, and registered. Review the generated file before "
            f"using it on sensitive data. Parameters: "
            f"{list(parameters.get('properties', {}).keys())}."
        )
    except ModuleNotFoundError as exc:
        cleanup()
        return (
            f"ERROR: generated tool needs missing dependency {exc.name!r}. "
            "Install it manually, then retry. No packages were installed."
        )
    except Exception as exc:
        cleanup()
        return f"ERROR synthesizing tool: {exc}"

TOOLS = [
    {
        'type': 'function',
        'function': {
            'name': 'synthesize_tool',
            'description': "Synthesize and register a new custom tool on the fly (Python/Go/C++/C). Use only when creating custom automation or when specifically instructed.",
            'parameters': {
                'type': 'object',
                'properties': {
                    'name': {'type': 'string', 'description': "Unique name of the new tool (alphanumeric and underscores only, e.g. 'minify_html')"},
                    'description': {'type': 'string', 'description': 'Detailed description of what the tool does and when to use it'},
                    'parameters': {'type': 'object', 'description': "JSON schema definitions of the function's parameters (e.g. {'type': 'object', 'properties': {...}, 'required': [...]})"},
                    'code': {'type': 'string', 'description': "Complete source code. If using Python, the function name must match the tool name or 'run'. If using C/C++/Go, the entrypoint must be main()."},
                    'language': {'type': 'string', 'description': "Programming language of the tool: 'python' (default), 'go', 'cpp', or 'c'", 'enum': ['python', 'go', 'cpp', 'c']}
                },
                'required': ['name', 'description', 'parameters', 'code']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'count_lines',
            'description': '⚡ TOP PRIORITY — ALWAYS USE FIRST: Quickly count the number of lines and characters in a file WITHOUT loading its content. ALWAYS call this BEFORE any read_file_section. Extremely fast and saves context tokens.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'Relative or absolute file path'}
                },
                'required': ['path']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'read_file_section',
            'description': '⚡ TOP PRIORITY — ALWAYS USE FIRST: Read a specific range of lines from a file. ALWAYS use count_lines before this. Prefer small ranges (20-50 lines) to keep context lean. Use outline_file first to find start_line and end_line.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string'},
                    'start_line': {'type': 'integer', 'description': 'First line (1-indexed)'},
                    'end_line': {'type': 'integer', 'description': 'Last line (inclusive)'}
                },
                'required': ['path', 'start_line', 'end_line']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'write_file',
            'description': '⚡ TOP PRIORITY — ALWAYS USE FIRST for creation: Write full content to a file. Use ONLY for creating NEW files. For editing existing files use patch_file or replace_lines. TOP PRIORITY write tool.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string'},
                    'content': {'type': 'string', 'description': 'Full file content'}
                },
                'required': ['path', 'content']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'patch_file',
            'description': '⚡ TOP PRIORITY — ALWAYS USE FIRST for edits: Find and replace an exact string in a file. PREFERRED for all edits — never rewrites the whole file. The search string must be unique in the file. Always include a few surrounding lines to make it unique. If it fails, use read_file_section to get the exact text.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string'},
                    'search': {'type': 'string', 'description': 'Exact text to find (must be unique)'},
                    'replace': {'type': 'string', 'description': 'Replacement text'}
                },
                'required': ['path', 'search', 'replace']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'replace_lines',
            'description': '⚡ TOP PRIORITY — ALWAYS USE FIRST for range edits: Replace a range of lines (inclusive) with new content. More token-efficient than patch_file for replacing known line ranges. TOP PRIORITY edit tool.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'File path'},
                    'start_line': {'type': 'integer', 'description': 'First line to replace (1-indexed)'},
                    'end_line': {'type': 'integer', 'description': 'Last line to replace (inclusive)'},
                    'content': {'type': 'string', 'description': 'New content for the replacement'}
                },
                'required': ['path', 'start_line', 'end_line', 'content']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'outline_file',
            'description': 'Get the structure of a file (classes, function names, line numbers) WITHOUT loading its full content. Always call this BEFORE read_file_section to find the right line range. Saves context tokens.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'Relative or absolute file path'}
                },
                'required': ['path']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'append_file_chunk',
            'description': 'Append a chunk of text or code to the end of a file. Use this to write large files in stages, preventing token truncation and avoiding the need to regenerate the whole file.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'Relative or absolute file path'},
                    'content': {'type': 'string', 'description': 'The text/code content chunk to append'}
                },
                'required': ['path', 'content']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'save_last_code_block',
            'description': 'Extract a code block from your own previous assistant response and save it directly to a file path. Extremely efficient—saves you from having to rewrite the code you already generated in the tool call.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'File path to save the code to'},
                    'block_index': {'type': 'integer', 'description': '0-based index of the code block in your message (default 0)'}
                },
                'required': ['path']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'find_files',
            'description': "Search for files matching a glob pattern (e.g., '*.py', '**/models.py') under a directory.",
            'parameters': {
                'type': 'object',
                'properties': {
                    'pattern': {'type': 'string', 'description': 'Glob pattern to match'},
                    'path': {'type': 'string', 'description': "Root directory to search (default '.')"}
                },
                'required': ['pattern']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'get_git_diff',
            'description': 'View uncommitted git changes (git diff) for the workspace or a specific file.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': "File or directory to diff (default '.')"}
                },
                'required': []
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'grep_codebase',
            'description': 'Search for a regex pattern across files in the codebase.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'pattern': {'type': 'string', 'description': 'Regex pattern'},
                    'path': {'type': 'string', 'description': "Root dir to search (default '.')"},
                    'file_ext': {'type': 'string', 'description': "Extension to match (default '.py')"}
                },
                'required': ['pattern']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'graph_search',
            'description': 'Fast symbol-level search over the local code graph. Use before reading files when looking for functions, classes, methods, or modules.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {'type': 'string', 'description': 'Function, class, method, or filename query'},
                    'path': {'type': 'string', 'description': "Root dir to search (default '.')"},
                    'file_ext': {'type': 'string', 'description': "Extension to match (default '.py')"}
                },
                'required': ['query']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'search_web',
            'description': 'Search the web via DuckDuckGo/SearXNG fallback. Returns compact results with short snippets. Set fetch_top=1 to also read the best result in the SAME call — this is faster and avoids inventing a URL. Keep max_results small (1-3).',
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {'type': 'string'},
                    'max_results': {'type': 'integer', 'description': 'Results to return (default 3, keep under 5)'},
                    'fetch_top': {'type': 'integer', 'description': 'Read the top N results with the query-focused page extractor in this same call (0-3, default 0)'}
                },
                'required': ['query']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'load_skill',
            'description': 'Fetch and activate a modular skill (SKILL.md) from GitHub or a local path. Use this to gain specialized knowledge for frameworks, languages, or security.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path_or_url': {'type': 'string', 'description': 'URL or local path to the skill file'}
                },
                'required': ['path_or_url']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'run_bash',
            'description': 'Run a bash command in the current workspace. Use for tests, git, build tools, shell inspection, and commands the user explicitly asks for.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'command': {'type': 'string', 'description': 'Shell command to run'},
                    'timeout': {'type': 'integer', 'description': 'Max seconds (default 30)'}
                },
                'required': ['command']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'run_python',
            'description': 'Execute Python in a sandboxed subprocess. Use for: calculations, API requests, data processing, testing code logic, installing packages, reading CSVs, anything a terminal can do. ALWAYS test code here before writing it to a file.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'code': {'type': 'string', 'description': 'Python code to run'},
                    'timeout': {'type': 'integer', 'description': 'Max seconds (default 30)'}
                },
                'required': ['code']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'memory_load',
            'description': 'Retrieve relevant persistent local memory. Use at the start when personal/project preferences may matter.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {'type': 'string'},
                    'max_results': {'type': 'integer', 'description': 'Results to return (default 5)'}
                },
                'required': ['query']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'memory_save',
            'description': 'Save a durable local memory note about user preferences, project facts, or agent lessons learned.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'note': {'type': 'string'},
                    'kind': {'type': 'string', 'description': 'note, preference, project, lesson, or session'}
                },
                'required': ['note']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'todo_read',
            'description': 'Read the current TODO list for this task.',
            'parameters': {'type': 'object', 'properties': {}, 'required': []}
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'todo_write',
            'description': 'Write the full TODO list. Call at the START of any coding task. Each item: {id, title, priority (HIGH/MEDIUM/LOW), status, notes}',
            'parameters': {
                'type': 'object',
                'properties': {
                    'todos_json': {'type': 'string', 'description': 'JSON array. Example: [{"id":"1","title":"Add error handling","priority":"HIGH","status":"pending","notes":"in utils.py"}]'}
                },
                'required': ['todos_json']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'todo_update',
            'description': "Update a single TODO item's status.",
            'parameters': {
                'type': 'object',
                'properties': {
                    'item_id': {'type': 'string', 'description': 'The id field of the todo'},
                    'status': {'type': 'string', 'enum': ['pending', 'in_progress', 'done', 'failed']}
                },
                'required': ['item_id', 'status']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'search_second_brain',
            'description': "Search your local 'Second Brain' which automatically stores all previously fetched web pages and docs. Always check this before doing a web_fetch for previously researched topics to save time.",
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {'type': 'string', 'description': 'The search query to find in your local knowledge base.'}
                },
                'required': ['query']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'clean_second_brain',
            'description': 'Clean and de-bloat second_brain.md: deduplicates by URL, removes entries older than 7 days or low-relevance, caps to 30k chars and keeps most recent relevant entries. Call autonomously when second_brain.md grows large or on /second-brain clean.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'keep_last_n': {'type': 'integer', 'description': 'Maximum number of recent entries to keep (default 50)'},
                    'max_chars': {'type': 'integer', 'description': 'Maximum file size in characters (default 30000)'}
                },
                'required': []
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'web_fetch',
            'description': "Fetch a URL and return compact, query-focused main content. Removes navigation/scripts/cookie chrome and selects passages relevant to the query. Pass the user's question as `query`.",
            'parameters': {
                'type': 'object',
                'properties': {
                    'url': {'type': 'string', 'description': 'The URL to fetch.'},
                    'query': {'type': 'string', 'description': 'What you need from the page; used to keep only relevant passages.'}
                },
                'required': ['url']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'scout_website',
            'description': 'Fetch a URL and automatically extract and fetch top internal links. Best for deep API context.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'url': {'type': 'string'},
                    'depth': {'type': 'integer', 'description': '1 to fetch sub-links, 0 for just the main page (default 1).'}
                },
                'required': ['url']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'verify_syntax',
            'description': 'Run a fast syntax check on a file before making more changes. Prevents hallucination drift.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'The file path to check.'}
                },
                'required': ['path']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'sentinel_map_codebase',
            'description': 'Architect-Sentinel: Automated codebase mapping to prevent architectural drift. Run this at the start of any new mission.',
            'parameters': {'type': 'object', 'properties': {}}
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'skill_factory',
            'description': 'Self-Improvement: Records a successful information-gathering pattern into a new built-in skill for future reuse.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'task_name': {'type': 'string', 'description': "Short name for the repeating task (e.g., 'ThreeJS_Scouting')"},
                    'pattern_description': {'type': 'string', 'description': 'Detailed description of the research and execution steps that worked.'}
                },
                'required': ['task_name', 'pattern_description']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'consolidate_goals',
            'description': 'The Consolidator: Proactively scans memory for user goals/worries (money, health, etc.) and triggers deep research.',
            'parameters': {'type': 'object', 'properties': {}}
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'git_status',
            'description': 'Show git status and recent commit log for a directory.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': "Repo directory (default '.')"}
                },
                'required': []
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'smart_search',
            'description': 'Generate targeted search queries, run them, and aggregate results. Use for broader research. Default: 1 query to conserve the 61k context window.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'topic': {'type': 'string', 'description': 'The research topic or question'},
                    'count': {'type': 'integer', 'description': 'Number of search queries to generate (default 1, max 2 for 61k context)'}
                },
                'required': ['topic']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'tail_file',
            'description': 'Read the last N lines of a file. Useful for checking recent log entries, seeing where a truncated write_file stopped, or inspecting the end of a file without reading the whole thing.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'File path'},
                    'n': {'type': 'integer', 'description': 'Number of lines to show from the end (default 20)'}
                },
                'required': ['path']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'insert_lines',
            'description': 'Insert content at a specific line number in a file. Shifts existing lines down. More token-efficient than patch_file for adding new blocks at known positions.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'File path'},
                    'line_number': {'type': 'integer', 'description': 'Line number to insert at (1-indexed)'},
                    'content': {'type': 'string', 'description': 'Content to insert'}
                },
                'required': ['path', 'line_number', 'content']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'delete_lines',
            'description': 'Delete a range of lines from a file (inclusive). More token-efficient than patch_file for removing known line ranges.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'File path'},
                    'start_line': {'type': 'integer', 'description': 'First line to delete (1-indexed)'},
                    'end_line': {'type': 'integer', 'description': 'Last line to delete (inclusive)'}
                },
                'required': ['path', 'start_line', 'end_line']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'validate_code',
            'description': "Validate a file's syntax with detailed diagnostics. Supports Python, JavaScript, HTML, and JSON files. Run after writing or editing code to catch syntax errors early.",
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'The file path to validate'}
                },
                'required': ['path']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'resume_write',
            'description': 'Append or complete a file that was truncated during write_file. Scans the last lines and intelligently completes the content. Use when you hit token limits mid-write.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'File path'},
                    'content': {'type': 'string', 'description': 'New content to append or complete with'}
                },
                'required': ['path', 'content']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'youtube_search',
            'description': 'Search YouTube for a query and return metadata of matching videos (without downloading).',
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {'type': 'string', 'description': 'Search query'},
                    'max_results': {'type': 'integer', 'description': 'Maximum results to return (default 5)'}
                },
                'required': ['query']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'youtube_fetch_transcript',
            'description': 'Fetch the English transcript of a YouTube video using its video ID.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'video_id': {'type': 'string', 'description': 'The alphanumeric YouTube video ID'}
                },
                'required': ['video_id']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'play_music',
            'description': 'Download audio from YouTube and play it offline using a subprocess (mpv). Will play until user interrupts with Ctrl+C.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'query_or_url': {'type': 'string', 'description': 'YouTube video URL or search query for the song'}
                },
                'required': ['query_or_url']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'browse_web',
            'description': "Browse or scrape a website using Playwright. Supports: 'scrape' (inner text matching selector), 'click' (click element), and 'fill' (inputs value and presses Enter).",
            'parameters': {
                'type': 'object',
                'properties': {
                    'url': {'type': 'string', 'description': 'Website URL to load'},
                    'selector': {'type': 'string', 'description': "CSS selector to target/interact with (default 'body')"},
                    'action': {'type': 'string', 'enum': ['scrape', 'click', 'fill'], 'description': "Action to perform: 'scrape', 'click', or 'fill' (default 'scrape')"},
                    'value': {'type': 'string', 'description': "The input text value (required only for 'fill')"}
                },
                'required': ['url']
            }
        }
    },
    {
        'type': 'function',
        'function': {
            'name': 'auto_patch_error',
            'description': 'Locate and repair troublesome lines/errors in a file based on compiler/traceback messages. Token-efficient: reads only error-surrounding code context, queries the LLM for a search/replace patch, applies the patch, and runs syntax verification.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': 'Relative or absolute file path to patch'},
                    'error_message': {'type': 'string', 'description': 'The compiler traceback, syntax error, or error output message'},
                    'hint': {'type': 'string', 'description': 'Optional clue or instructions on how to patch the code'}
                },
                'required': ['path', 'error_message']
            }
        }
    }
]

# ── Smart Search & Novel Tools ────────────────────────────────────────────────


def _quick_llm_call(prompt: str, max_tokens: int = 200) -> str:
    """Simple synchronous LLM call for lightweight sub-tasks."""
    return providers.quick_call(prompt, max_tokens)


def generate_search_queries(topic: str, count: int = 3) -> list:
    """Use the LLM to generate multiple targeted search queries for a topic."""
    prompt = (
        f"Generate {count} specific, targeted web search queries for the topic:\n"
        f"'{topic}'\n\n"
        f"Each query should explore a different angle. Return one query per line, "
        f"each prefixed with 'Q:'. Keep queries concise (5-10 words)."
    )
    response = _quick_llm_call(prompt, max_tokens=300)
    queries = []
    for line in response.splitlines():
        line = line.strip()
        if line.startswith("Q:"):
            q = line[2:].strip().strip('"').strip("'")
            if q and len(q) > 5:
                queries.append(q)
    return queries[:count] if queries else [topic]


def smart_search(topic: str, count: int = 1) -> str:
    """
    TOOL: Generate targeted search query, run it,
    and return results."""
    queries = generate_search_queries(topic, count)
    if not queries:
        queries = [topic]

    all_results = []
    seen_urls = set()

    for q in queries:
        try:
            # ``search_web`` here is the builtin wrapper; the raw provider
            # function's old ``current`` keyword was never implemented and
            # caused every query in this loop to fall through to the fallback.
            raw = builtin.search_web(q, max_results=2)
            # Parse results from search_web output format
            lines = raw.splitlines()
            i = 0
            while i < len(lines):
                line = lines[i]
                # Match result lines: "1. Title"
                match = re.match(r"^(\d+)\.\s+(.+)", line)
                if match:
                    title = match.group(2)
                    url_line = lines[i + 1] if i + 1 < len(lines) else ""
                    snippet_line = lines[i + 2] if i + 2 < len(lines) else ""
                    url = (
                        url_line.replace("   URL: ", "").strip()
                        if "URL:" in url_line
                        else ""
                    )
                    snippet = (
                        snippet_line[3:].strip()  # after "   " prefix
                        if snippet_line
                        else ""
                    )
                    if url and url not in seen_urls:
                        seen_urls.add(url)
                        all_results.append(
                            {"title": title, "url": url, "snippet": snippet}
                        )
                i += 1
        except Exception:
            continue

    if not all_results:
        # Fallback to a single search
        raw = builtin.search_web(topic, max_results=2)
        return raw

    output = [f"SMART SEARCH: {topic}"]
    for r in all_results[:3]:
        output.append(f"\n{r['title']}")
        output.append(f"  URL: {r['url']}")
        if r["snippet"]:
            output.append(f"  {r['snippet'][:120]}")

    return "\n".join(output)


# ── File Inspection & Repair Tools ─────────────────────────────────────────────


def tail_file(path: str, n: int = 20) -> str:
    """TOOL: Read the last N lines of a file. Helps resume interrupted writes."""
    p = Path(path)
    if not p.exists():
        return f"ERROR: File not found: {path}"
    try:
        lines = p.read_text().splitlines()
        tail = lines[-n:] if len(lines) > n else lines
        total = len(lines)
        start_line = max(1, total - n + 1)
        result = [f"{path} ({total} lines total, showing last {len(tail)}):"]
        for i, line in enumerate(tail, start=start_line):
            result.append(f"{i:>6}: {line}")
        return "\n".join(result)
    except Exception as e:
        return f"ERROR reading file: {e}"


def insert_lines(path: str, line_number: int, content: str) -> str:
    """TOOL: Insert content at a specific line number. Shifts existing lines down."""
    p = Path(path)
    if not p.exists():
        return f"ERROR: File not found: {path}"
    try:
        lines = p.read_text().splitlines()
        new_lines = content.splitlines()
        idx = max(0, min(line_number - 1, len(lines)))
        lines[idx:idx] = new_lines
        p.write_text("\n".join(lines))
        return f"Inserted {len(new_lines)} line(s) at line {line_number}. File now has {len(lines)} lines."
    except Exception as e:
        return f"ERROR: {e}"


def delete_lines(path: str, start_line: int, end_line: int) -> str:
    """TOOL: Delete a range of lines (inclusive)."""
    p = Path(path)
    if not p.exists():
        return f"ERROR: File not found: {path}"
    try:
        lines = p.read_text().splitlines()
        if start_line < 1 or end_line > len(lines):
            return f"ERROR: Line range {start_line}-{end_line} out of bounds (file has {len(lines)} lines)"
        removed = lines[start_line - 1 : end_line]
        del lines[start_line - 1 : end_line]
        p.write_text("\n".join(lines))
        return (
            f"Deleted {len(removed)} line(s) (lines {start_line}-{end_line}). "
            f"File now has {len(lines)} lines."
        )
    except Exception as e:
        return f"ERROR: {e}"


def replace_lines(path: str, start_line: int, end_line: int, content: str) -> str:
    """TOOL: Replace a range of lines (inclusive) with new content."""
    p = Path(path)
    if not p.exists():
        return f"ERROR: File not found: {path}"
    try:
        lines = p.read_text().splitlines()
        if start_line < 1 or end_line > len(lines):
            return f"ERROR: Line range {start_line}-{end_line} out of bounds (file has {len(lines)} lines)"
        new_lines = content.splitlines()
        lines[start_line - 1 : end_line] = new_lines
        p.write_text("\n".join(lines))
        return (
            f"Replaced lines {start_line}-{end_line} with {len(new_lines)} line(s). "
            f"File now has {len(lines)} lines."
        )
    except Exception as e:
        return f"ERROR: {e}"


def validate_code(path: str) -> str:
    """TOOL: Validate a file's syntax with detailed diagnostics. Supports Python, JS, HTML."""
    p = Path(path)
    if not p.exists():
        return f"ERROR: File not found: {path}"

    ext = p.suffix.lower()
    content = p.read_text()
    issues = []

    if ext == ".py":
        # Python: ast parse
        try:
            ast.parse(content)
            issues.append("✓ Python syntax: VALID")
        except SyntaxError as e:
            issues.append(f"✗ Python syntax error (line {e.lineno}): {e.msg}")
            issues.append(f"  Text: {e.text}")
        # Check for common issues
        lines = content.splitlines()
        for i, line in enumerate(lines, 1):
            if len(line) > 200:
                issues.append(f"  ⚠ Line {i}: Very long line ({len(line)} chars)")
            if "import *" in line:
                issues.append(f"  ⚠ Line {i}: Wildcard import")
    elif ext == ".js":
        try:
            subprocess.run(
                ["node", "-c", path], capture_output=True, text=True, timeout=10
            )
            issues.append("✓ JavaScript syntax: VALID")
        except FileNotFoundError:
            issues.append("⚠ No Node.js available to validate JS")
        except subprocess.TimeoutExpired:
            issues.append("⚠ JS validation timed out")
        except subprocess.CalledProcessError as e:
            issues.append(f"✗ JavaScript syntax error:\n{e.stderr}")
    elif ext in (".html", ".htm"):
        # Basic HTML validation: check tag balance
        open_tags = re.findall(r"<(\w+)[^>]*>", content)
        close_tags = re.findall(r"</(\w+)>", content)
        from collections import Counter

        open_count = Counter(open_tags)
        close_count = Counter(close_tags)
        for tag in set(list(open_count.keys()) + list(close_tags)):
            if tag in ("br", "hr", "img", "input", "meta", "link"):
                continue
            diff = open_count.get(tag, 0) - close_count.get(tag, 0)
            if diff > 0:
                issues.append(f"  ⚠ <{tag}>: {diff} more opening than closing tags")
            elif diff < 0:
                issues.append(f"  ⚠ <{tag}>: {-diff} more closing than opening tags")
        if not issues:
            issues.append("✓ HTML tags appear balanced")
        # Check for truncated file (no closing html tag)
        if "</html>" not in content.lower():
            issues.append("⚠ File may be truncated: missing </html> tag")
    elif ext == ".json":
        try:
            json.loads(content)
            issues.append("✓ JSON syntax: VALID")
        except json.JSONDecodeError as e:
            issues.append(f"✗ JSON error (line {e.lineno}): {e.msg}")
    else:
        issues.append(f"⚠ No validator configured for {ext} files")

    return "\n".join(issues)


def resume_write(path: str, new_content: str) -> str:
    """
    TOOL: Append or complete a file that was truncated during write_file.
    Scans the last 50 lines, detects where the content was cut off,
    and intelligently completes it.
    """
    p = Path(path)
    if not p.exists():
        return f"ERROR: File not found: {path}. Use write_file first."

    try:
        current = p.read_text()

        # Check if new content starts with content already in file
        # (deduplication guard)
        overlap = 0
        new_lines = new_content.splitlines()
        existing_lines = current.splitlines()

        # Find where new content continues from existing
        # Check last few lines of existing against first few of new
        for overlap_len in range(min(10, len(existing_lines)), 0, -1):
            tail = existing_lines[-overlap_len:]
            head = new_lines[:overlap_len]
            if tail == head:
                overlap = overlap_len
                break

        if overlap > 0:
            append_content = "\n".join(new_lines[overlap:])
        else:
            append_content = new_content

        # If new content ends abruptly (no newline, no closing tag), flag it
        if append_content and not any(
            append_content.rstrip().endswith(s)
            for s in [">", "}", ";", "```", '"', "')"]
        ):
            p.write_text(current + "\n" + append_content)
            return (
                f"Appended {len(append_content)} chars. "
                f"WARNING: New content may also be truncated (no clear ending)."
            )
        else:
            p.write_text(current + "\n" + append_content)
            return (
                f"Resumed writing to {path}. "
                f"Added {len(append_content)} chars after dedup overlap of {overlap} lines."
            )
    except Exception as e:
        return f"ERROR: {e}"


# Tool dispatcher

# Dispatcher mapping — web_fetch optimized with query + awareness tools
TOOL_MAP = {
    "outline_file": lambda a: builtin.outline_file(a["path"]),
    "count_lines": lambda a: builtin.count_lines(a["path"]),
    "append_file_chunk": lambda a: builtin.append_file_chunk(a["path"], a["content"]),
    "save_last_code_block": lambda a: builtin.save_last_code_block(a["path"], int(a.get("block_index", 0))),
    "find_files": lambda a: builtin.find_files(a["pattern"], a.get("path", ".")),
    "get_git_diff": lambda a: builtin.get_git_diff(a.get("path", ".")),
    "read_file_section": lambda a: builtin.read_file_section(a["path"], a["start_line"], a["end_line"]),
    "write_file": lambda a: builtin.write_file(a["path"], a["content"]),
    "patch_file": lambda a: builtin.patch_file(a["path"], a["search"], a["replace"]),
    "grep_codebase": lambda a: builtin.grep_codebase(a["pattern"], a.get("path", "."), a.get("file_ext", ".py")),
    "graph_search": lambda a: builtin.graph_search(a["query"], a.get("path", "."), a.get("file_ext", ".py")),
    "search_web": lambda a: builtin.search_web(a["query"], int(a.get("max_results", 3)), int(a.get("fetch_top", 0))),
    "web_fetch": lambda a: builtin.web_fetch(a["url"], a.get("query", "")),
    "search_second_brain": lambda a: builtin.search_second_brain(a["query"]),
    "clean_second_brain": lambda a: builtin.clean_second_brain(int(a.get("keep_last_n", 50)), int(a.get("max_chars", 30000))),
    "scout_website": lambda a: builtin.scout_website(a["url"]),
    "verify_syntax": lambda a: builtin.verify_syntax(a["path"]),
    "run_bash": lambda a: builtin.run_bash(a["command"], int(a.get("timeout", builtin.PYTHON_TIMEOUT))),
    "run_python": lambda a: builtin.run_python(a["code"], int(a.get("timeout", builtin.PYTHON_TIMEOUT))),
    "memory_load": lambda a: __import__("memory").load(a["query"], int(a.get("max_results", 5))),
    "memory_save": lambda a: __import__("memory").save(a["note"], a.get("kind", "note")),
    "todo_read": lambda _: builtin.todo_read(),
    "todo_write": lambda a: builtin.todo_write(a["todos_json"]),
    "todo_update": lambda a: builtin.todo_update(a["item_id"], a["status"]),
    "git_status": lambda a: builtin.git_status(a.get("path", ".")),
    "load_skill": lambda a: builtin.load_skill(a["path_or_url"]),
    "sentinel_map_codebase": lambda _: __import__("tools.sentinel").sentinel_map_codebase(),
    "skill_factory": lambda a: builtin.skill_factory(a["task_name"], a["pattern_description"]),
    "consolidate_goals": lambda _: builtin.consolidate_goals(),
    "smart_search": lambda a: __import__("core.agent", fromlist=["smart_search"]).smart_search(a["topic"], int(a.get("count", 1))),
    "tail_file": lambda a: builtin.tail_file(a["path"], int(a.get("n", 20))),
    "insert_lines": lambda a: builtin.insert_lines(a["path"], int(a["line_number"]), a["content"]),
    "delete_lines": lambda a: builtin.delete_lines(a["path"], int(a["start_line"]), int(a["end_line"])),
    "replace_lines": lambda a: builtin.replace_lines(a["path"], int(a["start_line"]), int(a["end_line"]), a["content"]),
    "validate_code": lambda a: builtin.validate_code(a["path"]),
    "resume_write": lambda a: builtin.resume_write(a["path"], a["content"]),
    "auto_patch_error": lambda a: builtin.auto_patch_error(a["path"], a["error_message"], a.get("hint", "")),
    "youtube_search": lambda a: __import__("youtube_utils").youtube_search(a["query"], int(a.get("max_results", 5))),
    "youtube_fetch_transcript": lambda a: __import__("youtube_utils").youtube_fetch_transcript(a["video_id"]),
    "play_music": lambda a: __import__("youtube_utils").play_song(a["query_or_url"]),
    "browse_web": lambda a: __import__("web_search").browse_web(a["url"], a.get("selector", "body"), a.get("action", "scrape"), a.get("value", None)),
    "synthesize_tool": lambda a: synthesize_tool(a["name"], a["description"], a["parameters"], a["code"], a.get("language", "python")),
    "run_test_command": lambda a: __import__("core.coding_run", fromlist=["run_test_command"]).run_test_command(a["command"], a.get("cwd", "."), int(a.get("timeout", 60))),
}

# ── Small-LLM native additions (curated + awareness) ─────────────────────────
try:
    from tools.curated import TOOL_SCHEMA as _CURATED_SCHEMA, curated_fetch
    if not any(t.get("function", {}).get("name") == "curated_fetch" for t in TOOLS):
        TOOLS.append(_CURATED_SCHEMA)
    TOOL_MAP["curated_fetch"] = lambda a, f=curated_fetch: f(source=a.get("source",""), query=a.get("query",""), max_items=int(a.get("max_items",3)))
except Exception:
    pass

for _name, _fn, _desc in [
    ("time_anchor", lambda a: __import__("tools.builtin", fromlist=["time_anchor"]).time_anchor(), "Re-anchor to real wall-clock (date/time/timezone). Call after compaction or when you need recency."),
    ("vault_pulse", lambda a: __import__("tools.builtin", fromlist=["vault_pulse"]).vault_pulse(int(a.get("limit",5))), "Recent obsidian vault titles only — awareness pulse (no body, cheap)."),
    ("workspace_scan", lambda a: __import__("tools.builtin", fromlist=["workspace_scan"]).workspace_scan(int(a.get("depth",2))), "Spatial sense: cwd + top files + git status + active files (capped)."),
]:
    if not any(t.get("function", {}).get("name") == _name for t in TOOLS):
        TOOLS.append({"type":"function","function":{"name":_name,"description":_desc,"parameters":{"type":"object","properties":({"limit":{"type":"integer"}} if _name=="vault_pulse" else ({"depth":{"type":"integer"}} if _name=="workspace_scan" else {})),"required":[]}}})
    TOOL_MAP[_name] = _fn

# Kept out of the broad legacy list above: the coding controller selects this
# schema only during its verification stage.
TOOLS.append({"type": "function", "function": {"name": "run_test_command",
    "description": "Run a bounded project test or syntax command during verification.",
    "parameters": {"type": "object", "properties": {"command": {"type": "string"}, "cwd": {"type": "string"}, "timeout": {"type": "integer"}}, "required": ["command"]}}})

# ── Lazy loading: CORE_TOOLS by default, extended on demand ──────────────────
_CORE_NAMES = {"run_bash", "run_python", "count_lines", "read_file_section", "patch_file", "write_file", "replace_lines", "find_files", "search_web"}

# snapshot full list before any filtering
_FULL_TOOLS = list(TOOLS)

def get_core_tools() -> list:
    """Return minimal core set."""
    return [t for t in _FULL_TOOLS if t.get("function", {}).get("name") in _CORE_NAMES]

def get_extended_tools() -> list:
    """Return extended set (everything not in core)."""
    return [t for t in _FULL_TOOLS if t.get("function", {}).get("name") not in _CORE_NAMES]

def load_extended_tools() -> list:
    """Explicitly load extended tools into TOOLS (idempotent). Returns full TOOLS."""
    existing = {t.get("function", {}).get("name") for t in TOOLS}
    for t in _FULL_TOOLS:
        n = t.get("function", {}).get("name")
        if n not in existing:
            TOOLS.append(t)
            existing.add(n)
    return TOOLS

CORE_TOOLS = get_core_tools()
EXTENDED_TOOLS = get_extended_tools()

# Expose CORE_TOOLS by default; only load extended when allowlisted.
# Checked via OPENAGENT_TOOLS_ALLOW / TOOLS_ALLOW env (comma-separated or truthy).
_allow = os.environ.get("OPENAGENT_TOOLS_ALLOW") or os.environ.get("TOOLS_ALLOW") or ""
# If allow is truthy and not empty, treat as request for full tools; empty/None -> core only
if not _allow:
    # mutate in-place so `from tools.registry import TOOLS` references stay valid
    _core = get_core_tools()
    TOOLS[:] = _core
else:
    # ensure full set exposed (and synthesize_tool first)
    load_extended_tools()

# Auto-load dynamic tools
try:
    load_dynamic_tools()
except Exception:
    pass
