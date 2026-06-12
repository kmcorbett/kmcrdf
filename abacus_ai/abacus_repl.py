import os
import sys
import logging
import readline
import signal
import argparse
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

        system_prompt = load_system_prompt(override=system_prompt_override)
        if system_prompt:
            self.messages.append({"role": "system", "content": system_prompt})
            print("[System prompt loaded]", flush=True)

        context = load_context_files(context_files or [])
        if context:
            self.messages.append({"role": "user", "content": context})
            self.messages.append({"role": "assistant", "content": "Got it. I have your context loaded."})
            print(f"[Context loaded from {len(context_files)} file(s)]", flush=True)

    def reset(self):
        self.messages = []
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

    def run(self):
        setup_readline()
        print(f"Abacus.AI REPL  model={ABACUS_MODEL}", flush=True)
        print("Commands: /exit  /clear  /load <file>  /history", flush=True)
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
                    snippet = m["content"][:60].replace("\n", " ")
                    print(f"  {m['role'].upper()}: {snippet}...", flush=True)
                continue
            elif user_input.startswith("/load "):
                self.load_file(user_input[6:])
                continue

            self.messages.append({"role": "user", "content": user_input})

            try:
                stream = self.client.chat.completions.create(
                    model=ABACUS_MODEL,
                    messages=self.messages,
                    stream=True,
                )
                print("ABACUS: ", end="", flush=True)
                full_response = ""
                for chunk in stream:
                    delta = chunk.choices[0].delta.content
                    if delta:
                        print(delta, end="", flush=True)
                        full_response += delta
                print("\n", flush=True)
                self.messages.append({"role": "assistant", "content": full_response})

            except Exception as e:
                logger.error(f"API error: {e}", exc_info=True)
                if self.messages and self.messages[-1]["role"] == "user":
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
