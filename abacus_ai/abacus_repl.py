import os
import sys
import json
import logging
import readline
import signal
import argparse
import subprocess
from pathlib import Path
from dotenv import load_dotenv
from openai import OpenAI

WORKSPACE = Path(__file__).resolve().parent

# --- Environment ---
ENV_FILE = os.getenv("ENV_FILE", ".env")
load_dotenv(ENV_FILE)


def require_env(name: str, default: str | None = None) -> str:
    value = os.getenv(name, default)
    if not value:
        raise RuntimeError(f"Missing required env var: {name}")
    return value


ABACUS_API_KEY = require_env("ABACUS_API_KEY")
ABACUS_BASE_URL = require_env("ABACUS_BASE_URL", "https://routellm.abacus.ai/v1")
ABACUS_MODEL = require_env("ABACUS_MODEL", "route-llm")
HISTORY_LENGTH = int(require_env("HISTORY_LENGTH", "1000"))
HISTORY_FILE = os.path.expanduser("~/.abacus_history")
# Max seconds a shell command launched via /exec or /shell may run before being killed.
SHELL_TIMEOUT = int(require_env("SHELL_TIMEOUT", "60"))

# --- Logger ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("abacus-repl")


# --- Readline ---
def setup_readline():
    if os.path.exists(HISTORY_FILE):
        try:
            readline.read_history_file(HISTORY_FILE)
        except Exception:
            pass
    readline.set_history_length(HISTORY_LENGTH)
    import atexit
    atexit.register(readline.write_history_file, HISTORY_FILE)


# --- Signal Handling ---
def handle_interrupt(signum, frame):
    print("\nInterrupt received. Type /exit or Ctrl-D to quit.", flush=True)


signal.signal(signal.SIGINT, handle_interrupt)


# --- System Prompt ---
def resolve_prompt_file(name: str) -> Path | None:
    p = Path(name)
    if p.is_absolute():
        return p if p.exists() else None
    workspace_path = WORKSPACE / p
    if workspace_path.exists():
        return workspace_path
    cwd_path = Path.cwd() / p
    if cwd_path.exists():
        return cwd_path
    return None


def load_system_prompt(override: str | None = None) -> str | None:
    """Precedence: CLI arg > ABACUS_SYSTEM_PROMPT env var > ABACUS_SYSTEM_PROMPT_FILE"""
    if override:
        logger.info("Using system prompt from CLI argument.")
        return override.strip()
    prompt = os.getenv("ABACUS_SYSTEM_PROMPT")
    if prompt:
        logger.info("Loading system prompt from ABACUS_SYSTEM_PROMPT env var.")
        return prompt.strip()
    name = os.getenv("ABACUS_SYSTEM_PROMPT_FILE")
    if name:
        path = resolve_prompt_file(name)
        if path:
            logger.info(f"Loading system prompt from file: {path}")
            return path.read_text(encoding="utf-8").strip()
        else:
            logger.warning(f"System prompt file not found: {name}")
    return None


# --- Shell Execution ---
def run_shell_command(command: str, timeout: int = SHELL_TIMEOUT) -> dict:
    """Execute a shell command safely via subprocess and capture its result.

    Returns a dict with keys: command, stdout, stderr, exit_code, error.
    Never raises -- all failure modes are reported through the returned dict so
    the REPL can keep running and display the problem gracefully.
    """
    command = command.strip()
    if not command:
        return {
            "command": command,
            "stdout": "",
            "stderr": "No command provided.",
            "exit_code": None,
            "error": "empty_command",
        }

    try:
        completed = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "command": command,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "exit_code": completed.returncode,
            "error": None,
        }
    except subprocess.TimeoutExpired as exc:
        partial_out = exc.stdout or ""
        partial_err = exc.stderr or ""
        if isinstance(partial_out, bytes):
            partial_out = partial_out.decode(errors="replace")
        if isinstance(partial_err, bytes):
            partial_err = partial_err.decode(errors="replace")
        return {
            "command": command,
            "stdout": partial_out,
            "stderr": (partial_err + f"\n[Command timed out after {timeout}s]").strip(),
            "exit_code": None,
            "error": "timeout",
        }
    except Exception as exc:  # noqa: BLE001 - report any execution failure gracefully
        logger.error(f"Shell execution error: {exc}", exc_info=True)
        return {
            "command": command,
            "stdout": "",
            "stderr": f"Failed to execute command: {exc}",
            "exit_code": None,
            "error": "exception",
        }


def format_shell_result(result: dict) -> str:
    """Render a shell result dict into a readable block for display/context."""
    parts = [f"$ {result['command']}"]
    if result.get("stdout"):
        parts.append("--- stdout ---\n" + result["stdout"].rstrip("\n"))
    if result.get("stderr"):
        parts.append("--- stderr ---\n" + result["stderr"].rstrip("\n"))
    code = result.get("exit_code")
    parts.append(f"--- exit code: {code if code is not None else 'N/A'} ---")
    return "\n".join(parts)


# --- Function Calling (Tools) ---
# Tool schema advertised to the model so it knows it can run shell commands.
SHELL_TOOL_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "execute_shell_command",
            "description": (
                "Execute a shell command on the user's local machine and return its "
                "standard output, standard error, and exit code. Use this whenever the "
                "user asks you to inspect, run, or modify something on their system "
                "(e.g. listing files, checking tool versions, running scripts, reading "
                "logs). Prefer non-destructive commands and avoid anything dangerous "
                "unless the user clearly asks for it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The exact shell command to execute, e.g. 'ls -la' or 'python --version'.",
                    }
                },
                "required": ["command"],
            },
        },
    }
]

# Capability note appended to (or used as) the system prompt so the model is
# explicitly aware it can run shell commands via the tool above.
SHELL_CAPABILITY_NOTE = (
    "You are running inside a terminal REPL on the user's machine and you DO have "
    "the ability to execute shell commands. You are provided a tool named "
    "`execute_shell_command` that runs a shell command and returns its stdout, "
    "stderr, and exit code. When a request requires inspecting or acting on the "
    "user's system, call this tool instead of saying you cannot run commands. "
    "After receiving the tool's output, incorporate the results into a clear, "
    "helpful answer. Prefer safe, non-destructive commands and explain what you ran."
)

DEFAULT_SYSTEM_PROMPT = "You are a helpful AI assistant. " + SHELL_CAPABILITY_NOTE


# --- Context Files ---
def load_context_files(paths: list[str]) -> str | None:
    if not paths:
        return None
    parts = []
    for p in paths:
        path = Path(p)
        if path.exists():
            logger.info(f"Loading context file: {path}")
            parts.append(f"### {path.name}\n\n{path.read_text(encoding='utf-8').strip()}\n")
        else:
            logger.warning(f"Context file not found: {path}")
    if not parts:
        return None
    return "Here is my current context:\n\n" + "\n\n".join(parts)


# --- REPL ---
class AbacusREPL:
    def __init__(self, system_prompt_override: str | None = None, context_files: list[str] | None = None):
        self.client = OpenAI(base_url=ABACUS_BASE_URL, api_key=ABACUS_API_KEY)
        self.messages = []
        # When True, executed shell commands and their output are appended to the
        # conversation context so the assistant is aware of what was run.
        self.exec_to_context = True
        # When True, advertise the execute_shell_command tool to the model so it can
        # run shell commands itself via function calling.
        self.tools_enabled = True
        # When True, ask the user to approve each command the AI wants to run.
        self.confirm_tools = True

        # Always give the model a tool-aware system prompt. If the user supplied
        # their own prompt, append the shell capability note so the model still
        # knows it can run commands; otherwise fall back to the default prompt.
        system_prompt = load_system_prompt(override=system_prompt_override)
        if system_prompt:
            combined = system_prompt + "\n\n" + SHELL_CAPABILITY_NOTE
            print("[System prompt loaded]", flush=True)
        else:
            combined = DEFAULT_SYSTEM_PROMPT
        self.messages.append({"role": "system", "content": combined})

        context = load_context_files(context_files or [])
        if context:
            self.messages.append({"role": "user", "content": context})
            self.messages.append({"role": "assistant", "content": "Got it. I have your context loaded."})
            print(f"[Context loaded from {len(context_files)} file(s)]", flush=True)

    def reset(self):
        # Preserve the leading system prompt so the model stays tool-aware.
        system_msgs = [m for m in self.messages if m.get("role") == "system"]
        self.messages = system_msgs
        print("[Context cleared]", flush=True)

    def load_file(self, path_str: str):
        path = Path(path_str.strip())
        if not path.exists():
            print(f"[File not found: {path}]", flush=True)
            return
        content = f"### {path.name}\n\n{path.read_text(encoding='utf-8').strip()}\n"
        self.messages.append({"role": "user", "content": f"Here is a file I want you to know about:\n\n{content}"})
        self.messages.append({"role": "assistant", "content": f"Got it. I've read {path.name}."})
        print(f"[Loaded: {path}]", flush=True)

    def exec_command(self, command: str):
        """Run a shell command, display its output, and optionally store it in context."""
        command = command.strip()
        if not command:
            print("[Usage: /exec <command>  or  /shell <command>]", flush=True)
            return

        result = run_shell_command(command)
        rendered = format_shell_result(result)
        print(rendered, flush=True)

        if self.exec_to_context:
            self.messages.append({
                "role": "user",
                "content": (
                    "I ran the following shell command in my terminal. "
                    "Here is the command and its output:\n\n" + rendered
                ),
            })
            self.messages.append({
                "role": "assistant",
                "content": "Got it. I've noted the command and its output.",
            })
            print("[Added to context]", flush=True)

    def toggle_exec_context(self):
        self.exec_to_context = not self.exec_to_context
        state = "ON" if self.exec_to_context else "OFF"
        print(f"[Shell output -> context is now {state}]", flush=True)

    def toggle_tools(self):
        self.tools_enabled = not self.tools_enabled
        state = "ON" if self.tools_enabled else "OFF"
        print(f"[AI shell tool is now {state}]", flush=True)

    def toggle_confirm(self):
        self.confirm_tools = not self.confirm_tools
        state = "ON" if self.confirm_tools else "OFF"
        print(f"[Confirm-before-run is now {state}]", flush=True)

    # --- Function calling helpers ---
    def _consume_stream(self, stream):
        """Consume a streaming completion, printing text and accumulating tool calls.

        Returns (content, tool_calls) where tool_calls is a list of dicts in the
        OpenAI tool_calls format (or an empty list if the model called no tools).
        """
        content = ""
        tool_acc = {}
        printed_prefix = False
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if getattr(delta, "content", None):
                if not printed_prefix:
                    print("ABACUS: ", end="", flush=True)
                    printed_prefix = True
                print(delta.content, end="", flush=True)
                content += delta.content
            for tcd in (getattr(delta, "tool_calls", None) or []):
                idx = tcd.index
                slot = tool_acc.setdefault(idx, {"id": None, "name": "", "arguments": ""})
                if tcd.id:
                    slot["id"] = tcd.id
                fn = getattr(tcd, "function", None)
                if fn:
                    if fn.name:
                        slot["name"] += fn.name
                    if fn.arguments:
                        slot["arguments"] += fn.arguments
        if printed_prefix:
            print("\n", flush=True)

        tool_calls = []
        for idx in sorted(tool_acc):
            slot = tool_acc[idx]
            tool_calls.append({
                "id": slot["id"] or f"call_{idx}",
                "type": "function",
                "function": {
                    "name": slot["name"],
                    "arguments": slot["arguments"] or "{}",
                },
            })
        return content, tool_calls

    def _execute_tool_call(self, tool_call: dict) -> str:
        """Execute a single tool call and return the JSON string result for the model."""
        name = tool_call["function"]["name"]
        raw_args = tool_call["function"].get("arguments") or "{}"
        try:
            args = json.loads(raw_args)
        except json.JSONDecodeError:
            args = {}

        if name != "execute_shell_command":
            print(f"[AI requested unknown tool: {name}]", flush=True)
            return json.dumps({"error": f"Unknown tool: {name}"})

        command = (args.get("command") or "").strip()
        if not command:
            return json.dumps({"error": "No command provided."})

        print(f"\n[AI wants to run]: {command}", flush=True)

        if self.confirm_tools:
            try:
                answer = input("    Execute this command? [y/N] ").strip().lower()
            except EOFError:
                answer = ""
            if answer not in ("y", "yes"):
                print("[Skipped by user]", flush=True)
                return json.dumps({
                    "command": command,
                    "error": "The user declined to run this command.",
                })

        result = run_shell_command(command)
        print(format_shell_result(result), flush=True)
        return json.dumps({
            "command": result["command"],
            "stdout": result["stdout"],
            "stderr": result["stderr"],
            "exit_code": result["exit_code"],
        })

    def _run_chat_turn(self, max_tool_rounds: int = 10):
        """Run one assistant turn, looping through any tool calls until it responds.

        Flow: AI responds (maybe with tool calls) -> execute each tool ->
        append results -> ask AI again -> repeat until no more tool calls.
        """
        for _ in range(max_tool_rounds):
            kwargs = {
                "model": ABACUS_MODEL,
                "messages": self.messages,
                "stream": True,
            }
            if self.tools_enabled:
                kwargs["tools"] = SHELL_TOOL_SCHEMA
                kwargs["tool_choice"] = "auto"

            stream = self.client.chat.completions.create(**kwargs)
            content, tool_calls = self._consume_stream(stream)

            assistant_msg = {"role": "assistant", "content": content or None}
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            self.messages.append(assistant_msg)

            if not tool_calls:
                return

            # Execute each tool call and feed the results back to the model.
            for tool_call in tool_calls:
                result_str = self._execute_tool_call(tool_call)
                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call["id"],
                    "content": result_str,
                })

        # Safety valve: too many consecutive tool rounds.
        print("[Stopped: reached maximum tool-call rounds]", flush=True)

    def run(self):
        setup_readline()
        print(f"Abacus.AI REPL  model={ABACUS_MODEL}", flush=True)
        print(
            "Commands: /exit  /clear  /load <file>  /history  "
            "/exec <cmd>  /shell <cmd>  /exec-context  /tools  /confirm",
            flush=True,
        )
        tstate = "ON" if self.tools_enabled else "OFF"
        cstate = "ON" if self.confirm_tools else "OFF"
        print(f"AI shell tool: {tstate}  |  Confirm-before-run: {cstate}", flush=True)
        print("-" * 48, flush=True)

        while True:
            try:
                user_input = input(">> ").strip()
            except EOFError:
                print("\nGoodbye!", flush=True)
                break

            if not user_input:
                continue

            if user_input == "/exit":
                print("Goodbye!", flush=True)
                break
            elif user_input == "/clear":
                self.reset()
                continue
            elif user_input == "/history":
                for m in self.messages:
                    content = m.get("content") or ""
                    snippet = content[:60].replace("\n", " ")
                    if m.get("tool_calls"):
                        cmds = ", ".join(
                            tc["function"]["name"] for tc in m["tool_calls"]
                        )
                        snippet = (snippet + f" [tool_calls: {cmds}]").strip()
                    print(f"  {m['role'].upper()}: {snippet}...", flush=True)
                continue
            elif user_input.startswith("/load "):
                self.load_file(user_input[6:])
                continue
            elif user_input == "/exec-context":
                self.toggle_exec_context()
                continue
            elif user_input.startswith("/exec ") or user_input == "/exec":
                self.exec_command(user_input[len("/exec"):])
                continue
            elif user_input.startswith("/shell ") or user_input == "/shell":
                self.exec_command(user_input[len("/shell"):])
                continue
            elif user_input == "/tools":
                self.toggle_tools()
                continue
            elif user_input == "/confirm":
                self.toggle_confirm()
                continue

            self.messages.append({"role": "user", "content": user_input})

            try:
                self._run_chat_turn()
            except Exception as e:
                logger.error(f"API error: {e}", exc_info=True)
                # Roll back this turn's user message and any partial tool/assistant
                # messages so the conversation stays in a consistent state.
                while self.messages and self.messages[-1].get("role") != "user":
                    self.messages.pop()
                if self.messages and self.messages[-1].get("role") == "user":
                    self.messages.pop()


# --- Entrypoint ---
def main():
    parser = argparse.ArgumentParser(description="Abacus.AI Terminal REPL")
    parser.add_argument(
        "--context", "-c",
        nargs="+",
        metavar="FILE",
        help="One or more files to load as initial context",
    )
    parser.add_argument(
        "--system-prompt", "-s",
        metavar="PROMPT",
        help="System prompt string (overrides env vars and file)",
    )
    args = parser.parse_args()
    repl = AbacusREPL(system_prompt_override=args.system_prompt, context_files=args.context)
    repl.run()


if __name__ == "__main__":
    main()
