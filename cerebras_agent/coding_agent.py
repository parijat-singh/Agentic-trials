"""
Cerebras Coding Agent using zai-glm-4.7.

Uses Cerebras Inference API with native tool calling for agentic coding tasks.
Set CEREBRAS_API_KEY in your environment or pass api_key when creating the client.
"""

import json
import os
import subprocess
from pathlib import Path

from cerebras.cloud.sdk import Cerebras


# --- Tool implementations ---

def read_file(path: str) -> str:
    """Read contents of a file. Use a relative or absolute path."""
    try:
        p = Path(path)
        if not p.exists():
            return f"Error: File not found: {path}"
        return p.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return f"Error reading file: {e}"


def write_file(path: str, content: str) -> str:
    """Write content to a file. Creates parent directories if needed."""
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"Successfully wrote {len(content)} characters to {path}"
    except Exception as e:
        return f"Error writing file: {e}"


def run_python(code: str) -> str:
    """Run Python code and return stdout/stderr. Use for quick scripts or computations."""
    try:
        result = subprocess.run(
            ["python", "-c", code],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=Path.cwd(),
        )
        out = result.stdout.strip() or "(no output)"
        err = result.stderr.strip()
        if err:
            return f"stdout: {out}\nstderr: {err}"
        return out
    except subprocess.TimeoutExpired:
        return "Error: Execution timed out after 30 seconds"
    except Exception as e:
        return f"Error: {e}"


def list_dir(path: str = ".") -> str:
    """List files and directories in the given path. Default is current directory."""
    try:
        p = Path(path)
        if not p.exists():
            return f"Error: Path not found: {path}"
        items = [x.name + ("/" if x.is_dir() else "") for x in p.iterdir()]
        return "\n".join(sorted(items)) or "(empty directory)"
    except Exception as e:
        return f"Error: {e}"


# Tool schema for Cerebras (OpenAI-compatible)
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "strict": True,
            "description": "Read the contents of a file. Use for inspecting code or config files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to the file (relative or absolute)"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "strict": True,
            "description": "Write content to a file. Creates parent directories if needed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to the file"},
                    "content": {"type": "string", "description": "Content to write"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_python",
            "strict": True,
            "description": "Execute Python code and return stdout. Use for quick scripts, tests, or computations.",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python code to execute"},
                },
                "required": ["code"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "strict": True,
            "description": "List files and directories in a path.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Directory path (default: current directory)",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]

AVAILABLE_FUNCTIONS = {
    "read_file": read_file,
    "write_file": write_file,
    "run_python": run_python,
    "list_dir": list_dir,
}

SYSTEM_PROMPT = """You are a helpful coding agent with access to tools. You can:
- read_file: read file contents
- write_file: create or overwrite files
- run_python: run Python code snippets
- list_dir: list directory contents

Use these tools to complete coding tasks. Plan steps, use tools, and summarize results."""


def run_agent(
    user_message: str,
    *,
    model: str = "zai-glm-4.7",
    api_key: str | None = None,
    max_tool_rounds: int = 10,
) -> str:
    """
    Run the Cerebras coding agent. Returns the final assistant response.
    """
    client = Cerebras(api_key=api_key or os.environ.get("CEREBRAS_API_KEY"))

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]

    for _ in range(max_tool_rounds):
        kwargs = {
            "model": model,
            "messages": messages,
            "tools": TOOLS,
            "parallel_tool_calls": False,
        }
        # zai-glm-4.7: clear_thinking=False keeps past reasoning for agentic workflows
        if model == "zai-glm-4.7":
            kwargs["clear_thinking"] = False

        response = client.chat.completions.create(**kwargs)
        msg = response.choices[0].message

        if not msg.tool_calls:
            return msg.content or ""

        # Append assistant message in API format
        assistant_msg = {"role": "assistant", "content": msg.content or ""}
        if hasattr(msg, "tool_calls") and msg.tool_calls:
            assistant_msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in msg.tool_calls
            ]
        messages.append(assistant_msg)

        for tc in msg.tool_calls:
            fn = tc.function
            name = fn.name
            if name not in AVAILABLE_FUNCTIONS:
                content = json.dumps({"error": f"Unknown tool: {name}"})
            else:
                args = json.loads(fn.arguments) if fn.arguments else {}
                try:
                    result = AVAILABLE_FUNCTIONS[name](**args)
                    content = result if isinstance(result, str) else json.dumps(result)
                except Exception as e:
                    content = json.dumps({"error": str(e)})

            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": content,
            })

    return "Reached max tool rounds without final response."


def main():
    import sys

    prompt = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else "List the files in the current directory."
    print("Query:", prompt)
    print("-" * 40)
    result = run_agent(prompt)
    print("Agent:", result)


if __name__ == "__main__":
    main()
