#!/usr/bin/env python3
"""Runs a terminal coding agent (Claude Code by default) on this computer for the PC Agent pipe in Open WebUI.

Each Open WebUI chat gets its own agent session and working folder. Messages in the chat become
tasks; the agent's text, tool calls and results stream back as JSON lines. Standard library only.

    python scripts/pc_agent_server.py --token-file ~/.config/pc-agent/token --root ~/Documents --root ~/Projects

Options worth knowing:
  --command        how to start the agent, as one string: --command "fish -c 'lclaude $argv' --" (default: claude)
  --root           folders the agent may work in (repeatable; default: your home folder)
  --max-mode       highest permission mode a chat may pick: read-only, edit, full (default: edit)
  --ollama-url / --model / --min-free-gb
                   optional: refuse to start when the model is not loaded and less RAM than this is free
  --auto-continue  when the agent stops early (it announced its next step instead of taking it, gave no
                   reply, hit an error or its process died), send "continue" automatically, up to this
                   many times per message (default 20; 0 = off). Two continues without progress end it.
  --min-avail-mb   optional: stop a running task when free RAM falls below this
                   Both are off by default, so a short spike never ends a task nobody is watching.

Chat commands, handled here without the agent:
  /help, /where, /cd PATH, /ls [PATH], /new (fresh session, same folder), /status,
  /mode [read-only|edit|full] (this chat's permission mode, capped by --max-mode)
"""

import argparse
import hmac
import http.server
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

MODES = {"read-only": "plan", "edit": "acceptEdits", "full": "bypassPermissions"}
ORDER = ["read-only", "edit", "full"]
HELP = (
    "Commands: `/where` shows the folder, `/cd PATH` changes it, `/ls [PATH]` lists folders, "
    "`/new` starts a fresh agent session, `/mode read-only|edit|full` sets what the agent may do in this chat, "
    "`/status` shows memory and model state. "
    "Anything else is a task for the agent."
)


# Tool results that mean the permission mode refused a step; nobody is there to approve it.
BLOCKED = ("requires approval", "was blocked", "haven't granted", "permission to use", "doesn't want to proceed")
# Tools that wait for a person; in an unattended run they only get rejected and stall the agent.
NO_HUMAN_TOOLS = "AskUserQuestion EnterPlanMode ExitPlanMode"


# Auto-continue: small models often end a reply by announcing the next step instead of taking it.
CONTINUE_PROMPT = (
    "Continue the task. If PROGRESS.md exists in the working folder, read it first to see what is done and what is next. "
    "Do the next step now with a tool call; do not describe it first. "
    "If the whole task is finished, reply with a short final report instead."
)
ANNOUNCE = re.compile(
    r"\b(let me|let's|i'll|i will|i am going to|i'm going to|going to|next,? i|now i|i need to|"
    r"launching|starting|proceeding|moving on)\b"
)
NOT_ANNOUNCE = re.compile(r"\b(let me know|if you|would you like|do you want|should i|anything else)\b")


def continue_reason(info):
    """Why a finished run should be continued automatically, or None when it really ended."""
    if not info.get("done"):
        return "the agent process ended without finishing"
    if info.get("subtype") not in ("success", "error_max_turns"):
        return f"the run ended with {info.get('subtype') or 'an error'}"
    text = (info.get("last_text") or "").strip()
    if not text:
        return "the agent ended without a reply"
    tail = text[-400:].lower()
    sentences = [x for x in re.split(r"(?<=[.!?])\s+", tail) if x.strip()]
    last = sentences[-1] if sentences else tail
    if last.rstrip().endswith("?") or NOT_ANNOUNCE.search(last):
        return None
    if last.rstrip().endswith(":") or ANNOUNCE.search(last):
        return "the agent stopped after announcing its next step"
    return None


def mem_available_mb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return -1


def clip(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + f"\n[... {len(text) - limit} more characters]"


def tool_summary(name, args):
    args = args or {}
    for key in ("command", "file_path", "path", "pattern", "url", "query", "description"):
        if args.get(key):
            return f"{name}: {clip(str(args[key]).splitlines()[0], 160)}"
    return name


class State:
    """Per-chat folder and agent session id, kept in a small JSON file."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def get(self, chat_id):
        with self.lock:
            return dict(self.data.get(chat_id) or {})

    def update(self, chat_id, **changes):
        with self.lock:
            entry = dict(self.data.get(chat_id) or {})
            entry.update(changes)
            entry["updated"] = int(time.time())
            self.data[chat_id] = entry
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1))
            os.replace(tmp, self.path)
            return entry


class Agent:
    ping_seconds = 5  # how often a running task checks memory and whether the chat is still listening
    retry_seconds = 30  # pause before continuing after the agent process ended without a result

    def __init__(self, args):
        self.args = args
        self.roots = [Path(os.path.expanduser(r)).resolve() for r in (args.root or ["~"])]
        self.state = State(os.path.expanduser(args.state))
        self.busy = threading.Lock()
        self.procs = set()  # running agent processes, ended when the server stops

    # --- folders -------------------------------------------------------------
    def resolve(self, raw, base=None):
        raw = (raw or "").strip().strip("'\"")
        if not raw:
            return None, "Give a folder."
        path = Path(os.path.expanduser(raw))
        if not path.is_absolute():
            path = Path(base or self.roots[0]) / path
        path = path.resolve()
        if not any(path == r or r in path.parents for r in self.roots):
            allowed = ", ".join(str(r) for r in self.roots)
            return None, f"`{path}` is outside the allowed folders ({allowed})."
        if not path.is_dir():
            return None, f"`{path}` is not an existing folder."
        return path, None

    def folder_for(self, chat_id, default):
        entry = self.state.get(chat_id)
        if entry.get("folder"):
            path, err = self.resolve(entry["folder"])
            if not err:
                return path, None
        return self.resolve(default or str(self.roots[0]))

    # --- model and memory ----------------------------------------------------
    def model_loaded(self):
        if not self.args.ollama_url or not self.args.model:
            return None
        try:
            with urllib.request.urlopen(self.args.ollama_url.rstrip("/") + "/api/ps", timeout=5) as r:
                names = [m.get("name", "") for m in json.load(r).get("models", [])]
        except Exception:
            return None
        want = self.args.model if ":" in self.args.model else self.args.model + ":latest"
        return want in names

    def status_text(self):
        loaded = self.model_loaded()
        model = "unknown" if loaded is None else ("loaded" if loaded else "not loaded")
        busy = "running a task" if self.busy.locked() else "idle"
        return f"Free RAM: {mem_available_mb() / 1024:.1f} GB. Model `{self.args.model or '?'}`: {model}. Agent: {busy}."

    def memory_gate(self):
        if self.args.min_free_gb <= 0 or self.model_loaded() is not False:
            return None
        free = mem_available_mb() / 1024
        if free >= self.args.min_free_gb:
            return None
        return (
            f"Not starting: the model is not loaded and only {free:.1f} GB of RAM is free, "
            f"but loading it needs about {self.args.min_free_gb:g} GB. Close programs on the PC and send the task again."
        )

    # --- commands ------------------------------------------------------------
    def command(self, chat_id, text, default_folder):
        parts = text.strip().split(None, 1)
        cmd, rest = parts[0].lower(), (parts[1] if len(parts) > 1 else "")
        folder, err = self.folder_for(chat_id, default_folder)
        if cmd == "/help":
            return HELP
        if cmd == "/status":
            return self.status_text()
        if cmd == "/where":
            entry = self.state.get(chat_id)
            mode = f", mode `{entry['mode']}`" if entry.get("mode") else ""
            return err or f"Working folder: `{folder}`{mode}" + (" (session in progress)" if entry.get("session_id") else "")
        if cmd == "/mode":
            want = rest.strip().lower()
            if not want:
                current = self.state.get(chat_id).get("mode") or "the pipe's setting"
                return f"Mode in this chat: {current}. Choose with `/mode read-only`, `/mode edit` or `/mode full` (allowed up to `{self.args.max_mode}`)."
            if want not in MODES:
                return "Modes: `read-only` (look only), `edit` (change files, no commands), `full` (run any command)."
            if ORDER.index(want) > ORDER.index(self.args.max_mode):
                return f"This server allows at most `{self.args.max_mode}`."
            self.state.update(chat_id, mode=want)
            return f"Mode in this chat is now `{want}`."
        if cmd == "/cd":
            path, err2 = self.resolve(rest, folder)
            if err2:
                return err2
            self.state.update(chat_id, folder=str(path), session_id=None)
            return f"Working folder is now `{path}`. A fresh agent session starts with the next task."
        if cmd == "/new":
            self.state.update(chat_id, session_id=None)
            return "Fresh agent session; the next task starts without the earlier context."
        if cmd == "/ls":
            path, err2 = self.resolve(rest or str(folder), folder)
            if err2:
                return err2
            try:
                dirs = sorted(p.name for p in path.iterdir() if p.is_dir() and not p.name.startswith("."))
            except OSError as e:
                return f"Cannot list `{path}`: {e}"
            listing = "\n".join(f"- {d}/" for d in dirs[:200]) or "(no folders)"
            return f"Folders in `{path}`:\n{listing}"
        return None

    # --- running a task ------------------------------------------------------
    def run(self, chat_id, message, default_folder, mode, max_turns, emit):
        folder, err = self.folder_for(chat_id, default_folder)
        if err:
            emit({"type": "error", "text": err})
            return
        mode = self.state.get(chat_id).get("mode") or mode
        mode = mode if mode in MODES else "edit"
        if ORDER.index(mode) > ORDER.index(self.args.max_mode):
            mode = self.args.max_mode
        queued = False
        while not self.busy.acquire(timeout=self.ping_seconds):
            # One task at a time; later ones wait their turn instead of being refused.
            if not queued:
                emit({"type": "status", "text": "Queued: another task is running; this one starts when it ends"})
                queued = True
            if not emit({"type": "ping"}):
                return  # the chat stopped waiting
        try:
            gate = self.memory_gate()
            if gate:
                emit({"type": "error", "text": gate})
                return
            emit({"type": "status", "text": f"Working in {folder} ({mode})", "folder": str(folder), "mode": mode})
            prompt, auto, stalls, crashes, seconds, info = message, 0, 0, 0, 0, {}
            while True:
                session = self.state.get(chat_id).get("session_id")
                argv = list(self.args.command) + [
                    "-p", prompt,
                    "--output-format", "stream-json", "--verbose",
                    "--permission-mode", MODES[mode],
                    "--disallowedTools", NO_HUMAN_TOOLS,
                ]
                if int(max_turns or 0) > 0:
                    argv += ["--max-turns", str(int(max_turns))]  # 0 or missing = no step limit
                if session:
                    argv += ["--resume", session]
                info = self._stream(argv, folder, chat_id, emit, mode)
                seconds += info.get("seconds") or 0
                if info.get("stopped"):
                    emit({"type": "error", "text": f"Task stopped: {info['stopped']}."})
                    return
                why = continue_reason(info)
                if not why or self.args.auto_continue <= 0:
                    break
                # An automatic continue without one successful tool step made no progress; two in a row end it.
                stalls = stalls + 1 if auto and info.get("done") and not info.get("ok_tools") else 0
                if stalls >= 2:
                    emit({"type": "text", "text": "_Not continuing: the last two automatic continues made no progress._"})
                    break
                if auto >= self.args.auto_continue:
                    emit({"type": "text", "text": f"_Not continuing: reached {auto} automatic continues. Send `continue` to go on._"})
                    break
                auto += 1
                emit({"type": "text", "text": f"_Auto-continue {auto}: {why}._"})
                emit({"type": "status", "text": f"Auto-continue {auto}"})
                if info.get("done"):
                    crashes = 0
                else:
                    # A crash or a backend hiccup (Ollama restarting, the model reloading): wait longer each time.
                    crashes += 1
                    time.sleep(min(self.retry_seconds * 2 ** (crashes - 1), self.retry_seconds * 20))
                prompt = CONTINUE_PROMPT
            if info.get("done"):
                emit({"type": "done", "subtype": info.get("subtype"), "turns": info.get("turns"), "seconds": seconds})
            else:
                tail = info.get("stderr") or ""
                emit({"type": "error", "text": "The agent ended without a result." + (f"\n{tail}" if tail else "")})
        finally:
            self.busy.release()

    def _stream(self, argv, folder, chat_id, emit, mode="edit"):
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
        proc = subprocess.Popen(argv, cwd=str(folder), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, bufsize=1, start_new_session=True, env=env)
        self.procs.add(proc)
        stop = threading.Event()
        reason = []

        def kill(why):
            if not stop.is_set():
                reason.append(why)
                stop.set()
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass

        def watch():
            # Keeps the connection alive (a dropped client means the user pressed stop) and guards memory.
            while proc.poll() is None and not stop.is_set():
                time.sleep(self.ping_seconds)
                if self.args.min_avail_mb > 0 and 0 <= mem_available_mb() < self.args.min_avail_mb:
                    kill(f"free RAM fell below {self.args.min_avail_mb} MB")
                    break
                if not emit({"type": "ping"}):
                    kill("the chat stopped the task")
                    break

        threading.Thread(target=watch, daemon=True).start()
        names, done, blocked = {}, False, 0
        info = {"done": False, "tools": 0, "ok_tools": 0, "last_text": ""}
        try:
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get("type")
                if kind == "system" and event.get("subtype") == "init" and event.get("session_id"):
                    self.state.update(chat_id, session_id=event["session_id"], folder=str(folder))
                elif kind == "assistant":
                    for block in (event.get("message") or {}).get("content") or []:
                        if block.get("type") == "text" and block.get("text", "").strip():
                            info["last_text"] = block["text"]
                            ok = emit({"type": "text", "text": block["text"]})
                        elif block.get("type") == "tool_use":
                            info["tools"] += 1
                            info["last_text"] = ""
                            names[block.get("id")] = block.get("name")
                            ok = emit({"type": "tool_start", "id": block.get("id"), "name": block.get("name"),
                                       "summary": tool_summary(block.get("name"), block.get("input"))})
                        else:
                            continue
                        if not ok:
                            kill("the chat stopped the task")
                elif kind == "user":
                    for block in (event.get("message") or {}).get("content") or []:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            content = block.get("content")
                            if isinstance(content, list):
                                content = "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
                            if block.get("is_error") and any(m in str(content) for m in BLOCKED):
                                blocked += 1
                            elif not block.get("is_error"):
                                info["ok_tools"] += 1
                            if not emit({"type": "tool_end", "id": block.get("tool_use_id"),
                                         "name": names.get(block.get("tool_use_id"), ""),
                                         "output": clip(content, 2000), "is_error": bool(block.get("is_error"))}):
                                kill("the chat stopped the task")
                elif kind == "result":
                    done = True
                    if blocked and mode != "full":
                        nxt = ORDER[min(ORDER.index(mode) + 1, len(ORDER) - 1)]
                        emit({"type": "text", "text": (
                            f"_{blocked} step(s) were blocked by the `{mode}` mode; nobody can approve them from here. "
                            f"Send `/mode {nxt}` and repeat the task if it should be allowed._")})
                    if event.get("session_id"):
                        self.state.update(chat_id, session_id=event["session_id"])
                    info.update(done=True, subtype=event.get("subtype"), turns=event.get("num_turns"),
                                seconds=round((event.get("duration_ms") or 0) / 1000))
                if stop.is_set():
                    break
        finally:
            if proc.poll() is None:
                kill(reason[0] if reason else "finished")
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
            stderr = (proc.stderr.read() or "").strip() if proc.stderr else ""
            self.procs.discard(proc)
        if reason and reason[0] != "finished":
            info["stopped"] = reason[0]
        lines = [l for l in stderr.splitlines() if "unrecognized_model" not in l]
        info["stderr"] = clip("\n".join(lines[-5:]), 800) if lines else ""
        return info


class Handler(http.server.BaseHTTPRequestHandler):
    agent = None
    token = ""
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _auth(self):
        given = self.headers.get("Authorization", "")
        if not self.token or not hmac.compare_digest(given, f"Bearer {self.token}"):
            self._json(401, {"error": "unauthorized"})
            return False
        return True

    def _json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._auth():
            return
        if self.path == "/health":
            self._json(200, {"ok": True, "status": self.agent.status_text(), "roots": [str(r) for r in self.agent.roots],
                             "max_mode": self.agent.args.max_mode})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._auth():
            return
        if self.path != "/chat":
            self._json(404, {"error": "not found"})
            return
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            self._json(400, {"error": "invalid JSON"})
            return
        chat_id = str(req.get("chat_id") or "default")
        message = str(req.get("message") or "").strip()
        default_folder = str(req.get("default_folder") or "")
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        lock = threading.Lock()

        def emit(event):
            try:
                with lock:
                    self.wfile.write((json.dumps(event) + "\n").encode())
                    self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        preview = " ".join(message.split())[:80]
        sys.stderr.write(f"chat {chat_id[:8]}: {preview}\n")
        if not message:
            emit({"type": "error", "text": "Empty message."})
            return
        if message.startswith("/"):
            reply = self.agent.command(chat_id, message, default_folder)
            if reply is not None:
                emit({"type": "text", "text": reply})
                emit({"type": "done", "subtype": "command"})
                return
        self.agent.run(chat_id, message, default_folder, str(req.get("mode") or "edit"), req.get("max_turns") or 0, emit)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--token-file", required=True, help="File holding the shared secret the pipe sends.")
    p.add_argument("--root", action="append", help="Folder the agent may work in; repeatable. Default: home.")
    p.add_argument("--command", default="claude", help="Agent command as one string (shell quoting); the task arguments are appended.")
    p.add_argument("--max-mode", choices=ORDER, default="edit")
    p.add_argument("--state", default="~/.local/state/pc-agent/chats.json")
    p.add_argument("--ollama-url", default="")
    p.add_argument("--model", default="")
    p.add_argument("--min-free-gb", type=float, default=0, help="RAM needed to load the model; 0 = no check (default).")
    p.add_argument("--auto-continue", type=int, default=20,
                   help="Continue automatically up to this many times when the agent stops early; 0 = off.")
    p.add_argument("--min-avail-mb", type=int, default=0, help="Stop a task below this much free RAM; 0 = off (default).")
    args = p.parse_args(argv)
    args.command = shlex.split(args.command)

    token = Path(os.path.expanduser(args.token_file)).read_text().strip()
    if len(token) < 16:
        sys.exit("The token must be at least 16 characters.")
    Handler.agent, Handler.token = Agent(args), token
    def shutdown(signum, frame):
        # Stopping or restarting the server ends its agents too, so none keeps working unseen in a session
        # that a later task would resume at the same time.
        for proc in list(Handler.agent.procs):
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    server = http.server.ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    roots = ", ".join(str(r) for r in Handler.agent.roots)
    print(f"PC agent on {args.host}:{args.port}; folders: {roots}; command: {shlex.join(args.command)}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
