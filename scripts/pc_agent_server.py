#!/usr/bin/env python3
"""Runs a terminal coding agent (Claude Code by default) on this computer for the PC Agent pipe in Open WebUI.

Each Open WebUI chat gets its own agent session and working folder. Messages in the chat become
tasks; the agent's text, tool calls and results stream back as JSON lines. Standard library only.

    python scripts/pc_agent_server.py --token-file ~/.config/pc-agent/token --root ~/Documents --root ~/Projects

Options worth knowing:
  --command        how to start the agent, as one string: --command "fish -c 'myagent $argv' --" (default: claude)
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
  /mode [read-only|edit|full] (this chat's permission mode, capped by --max-mode),
  /stop (end the running task now)

Messages sent while a task runs (Open WebUI's message queue setting off) reach the agent after its current
step, through a hook. "pause", "wait" or "stop" makes it wrap up: finish the step, stop what it started, update
PROGRESS.md, commit and report. /stop (like the stop button) ends it at once.
"""

import argparse
import collections
import hmac
import http.server
import json
import os
import queue
import re
import select
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

MODES = {"read-only": "plan", "edit": "acceptEdits", "full": "bypassPermissions"}
ORDER = ["read-only", "edit", "full"]
HELP = (
    "Commands: `/where` shows the folder, `/cd PATH` changes it, `/ls [PATH]` lists folders, "
    "`/new` starts a fresh agent session, `/mode read-only|edit|full` sets what the agent may do in this chat, "
    "`/status` shows memory and model state, `/stop` ends the running task. "
    "Anything else is a task for the agent."
)


# Tool results that mean the permission mode refused a step; nobody is there to approve it.
BLOCKED = ("requires approval", "was blocked", "haven't granted", "permission to use", "doesn't want to proceed")
# Tools that wait for a person; in an unattended run they only get rejected and stall the agent.
NO_HUMAN_TOOLS = "AskUserQuestion EnterPlanMode ExitPlanMode"


# Auto-continue: small models often end a reply by announcing the next step instead of taking it.
TASK_RULES = (
    "For complex tasks, track the requested outcomes and constraints. Check the key assumption first. "
    "Use results to choose the next action. When a step fails, diagnose it before changing approach. "
    "Check the actual result against each request before finishing. Report what changed, how you verified it "
    "and any unresolved issue. For simple questions, answer directly."
)
CONTINUE_PROMPT = (
    "Continue the task. If PROGRESS.md exists in the working folder, read it first to see what is done and what is next, "
    "and read its \"Failed approaches\" section: never repeat anything listed there. "
    "Do the next step now with a tool call; do not describe it first. "
    "If the whole task is finished, report the verified result. If no permitted step remains, "
    "state the blocker and what is unfinished."
)
ANNOUNCE = re.compile(
    r"\b(let me|let's|i'll|i will|i am going to|i'm going to|going to|next,? i|now i|i need to|"
    r"launching|starting|proceeding|moving on)\b"
)
NOT_ANNOUNCE = re.compile(r"\b(let me know|if you|would you like|do you want|should i|anything else)\b")

# Messages sent to a chat while its task runs go to an inbox file. A PostToolUse hook in the agent reads it
# after each step and hands the text to the model, the way a person types into a running Claude Code.
# "pause ...", "wait ...", "hold on ..." pause; "stop" only on its own ("stop now"), so "stop using grep" is an instruction.
PAUSE = re.compile(r"^\W*((pause|wait|hold on|halt)\b|stop(\s+(it|now|please|for now|here|there))*\W*$)", re.IGNORECASE)


WRAP_UP = (
    "They want you to pause. Wrap up calmly, without starting new work: let the current step finish or stop it safely, "
    "stop any background processes you started (servers, watchers, frida and the like), "
    "update PROGRESS.md with what is done, the exact state and the next step, and commit if this is a git repository. "
    "Then end with a short report: where you stopped, what is half-done, and how to resume."
)


def inbox_note(messages, after_last_step=False):
    """What the agent is told. messages: (kind, text) pairs; kind "user" is typed by the person, "rethink" comes from the server."""
    users = [t for k, t in messages if k == "user"]
    notes = [t for k, t in messages if k != "user"]
    if any(PAUSE.match(m) for m in users):
        listed = "\n".join(f"- {m}" for m in users)
        intro = "The user sent this while you were working" + (" (it arrived after your last step)" if after_last_step else "")
        return f"{intro}:\n{listed}\n{WRAP_UP}"
    parts = []
    if users:
        listed = "\n".join(f"- {m}" for m in users)
        intro = "The user sent this while you were working" + (" (it arrived after your last step)" if after_last_step else "")
        parts.append(
            f"{intro}:\n{listed}\nApply messages in order. The newest correction wins where they conflict. "
            "Keep the original goal unless the user replaces it. Answer a side question briefly and resume. "
            "Skip superseded steps. For a correction or status request, answer in one short sentence "
            "with the actual state and what will change. No headings, tables, recap or follow-up offer."
        )
    return "\n\n".join(parts + notes)


def read_inbox(folder):
    """Takes the waiting messages: one file each, renamed into place whole, removed by whoever reads it first."""
    messages = []
    for f in sorted(Path(folder).glob("*.json")):
        try:
            data = json.loads(f.read_text())
            text, kind = str(data["text"]), str(data.get("kind") or "user")
            f.unlink()
        except (OSError, ValueError, KeyError, TypeError):
            continue
        messages.append((kind, text))
    return messages


def inbox_hook(path):
    """Run by the agent after every tool call (see Agent.hook_settings)."""
    try:
        event = json.load(sys.stdin).get("hook_event_name") or "PostToolUse"
    except (ValueError, AttributeError):
        event = "PostToolUse"
    messages = read_inbox(path)
    if messages:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": inbox_note(messages)}}))
    return 0


# Stuck detection: a small model that meets a wall tends to run the same kind of command again and again with
# tiny changes, and a context summary erases the memory of having tried. The server counts failures and, after a
# few, tells the agent to stop, write the failures down, and look for a different way (it never ends the task).
READ_ONLY = {
    "grep", "rg", "cat", "ls", "find", "head", "tail", "sed", "wc", "strings", "file", "stat", "du", "diff", "sort",
    "awk", "pwd", "which", "readelf", "objdump", "nm", "xxd", "hexdump", "echo", "git", "sleep", "jq", "cut", "tr", "uniq",
}
WRAPPERS = {"sudo", "time", "nohup", "env", "timeout", "nice", "exec", "command", "builtin"}
FAIL_TEXT = re.compile(
    r"\b(failed|timed out|timeout|was reached|terminated|denied|refused|no such file|not found|unable to|cannot|"
    r"can't|traceback|segmentation fault|killed|aborted)\b", re.IGNORECASE)

RETHINK = (
    "Stuck check: {what}. Do not run another command of this kind yet. Stop and rethink, but do not give up on the task:\n"
    "1. Open PROGRESS.md and add (or extend) a section \"## Failed approaches - do not retry\" with one line for each thing "
    "you tried: the command or idea, the exact error, and your best guess why it failed. Include this one. These are failures: "
    "never run them again, not even with other options.\n"
    "2. Write down at least two genuinely different ways to reach the same goal (another tool, method or source, not the same "
    "command with other arguments). Say which looks most likely to work and why, and put it under \"Next\".\n"
    "3. If none of them is workable, mark that part \"blocked\" in PROGRESS.md with the reason and go on with the next "
    "unfinished part of the task.\n"
    "Then continue with a tool call."
)


MEMORY_NOTE = (
    "Memory check: {n} steps have passed since PROGRESS.md was last updated. Your context gets summarized and you then forget "
    "details, so write them down now, before the next step. Keep these sections in PROGRESS.md:\n"
    "- Done: each finished step with its result and the files it made.\n"
    "- Facts: what you verified (paths, versions, names), and every command that worked, written out exactly, so you never have "
    "to rediscover it.\n"
    "- Failed approaches - do not retry: what you tried, the exact error, why you think it failed.\n"
    "- Next: the very next step.\n"
    "Before you start any step, check Done and Failed approaches: if it is there, it is not new, do not do it again. "
    "Keep the file under about 150 lines: move old detail into PROGRESS-archive.md and leave one line each. Then continue."
)
REREAD_NOTE = (
    "Memory check: your context was just summarized, so details are missing and anything you think you remember may be wrong. "
    "Before your next step, read PROGRESS.md (Done, Facts, Failed approaches, Next) and work from that. Do not redo what is in Done, "
    "and never repeat what is under Failed approaches."
)
NOTICES = {
    "rethink": "_Stuck check: the agent was told to stop, write down what failed and try a different way._",
    "memory": "_Memory check: the agent was told to save or re-read its notes in PROGRESS.md._",
}


def progress_mtime(folder):
    try:
        return (Path(folder) / "PROGRESS.md").stat().st_mtime_ns
    except OSError:
        return None


def program(command):
    """The program a shell command runs: 'cd x && VAR=1 sudo frida -p 5' gives 'frida'."""
    for segment in re.split(r"&&|\|\||;|\|", str(command).split("\n")[0]):
        try:
            words = shlex.split(segment)
        except ValueError:
            words = segment.split()
        words = [w for w in words if w not in WRAPPERS and not re.match(r"^\w+=", w) and not re.match(r"^-|^\d+$", w)]
        if words and os.path.basename(words[0]) != "cd":
            return os.path.basename(words[0]).lower()
    return ""


class Stuck:
    """Notices an agent repeating something that keeps failing, within one message's task."""

    WINDOW, LIMIT = 8, 6  # this many of the last 8 attempts with one program failed
    SAME = 3  # one command (numbers ignored) failed this many times
    COOLDOWN = 6  # results to wait after a note before the next one

    def __init__(self):
        self.recent, self.same, self.raised, self.cool = {}, {}, {}, 0

    @staticmethod
    def failed(name, args, output, is_error):
        text = str(output or "")
        if any(m in text for m in BLOCKED):
            return False  # a permission block is handled by the mode notice, not by this
        if is_error:
            return True
        if name == "Bash":
            cmd = str((args or {}).get("command") or "")
            return program(cmd) not in READ_ONLY and bool(FAIL_TEXT.search(text[:1500]))
        return False

    def record(self, name, args, output, is_error):
        """Returns None, or what to tell the agent and note down once an attempt looks like a loop."""
        cmd = str((args or {}).get("command") or "") if name == "Bash" else ""
        key = (program(cmd) or name) if name == "Bash" else name
        norm = re.sub(r"\d+", "#", " ".join(cmd.split()))[:200] if cmd else ""
        bad = self.failed(name, args, output, is_error)
        history = self.recent.setdefault(key, [])
        history.append(bad)
        del history[:-self.WINDOW]
        if norm:
            self.same[norm] = self.same.get(norm, 0) + 1 if bad else 0
        if self.cool > 0:
            self.cool -= 1
            return None
        why = None
        if norm and self.same.get(norm, 0) >= self.SAME:
            why = f"the same command failed {self.same[norm]} times in a row"
        elif sum(history) >= self.LIMIT:
            why = f"{sum(history)} of the last {len(history)} `{key}` attempts failed"
        if not why:
            return None
        lines = [l.strip() for l in str(output or "").splitlines() if l.strip()]
        error = next((l for l in lines if FAIL_TEXT.search(l)), lines[-1] if lines else "no output")
        times = self.raised[key] = self.raised.get(key, 0) + 1
        what = why + (f" (this is the {times}th time `{key}` has come up)" if times > 1 else "")
        self.recent[key], self.cool = [], self.COOLDOWN
        for k in [k for k in self.same if self.same[k] >= self.SAME or k == norm]:
            self.same[k] = 0
        example = clip(cmd or name, 120).replace("\n", " ")
        return {"note": RETHINK.format(what=what), "ledger": f"{why}: {example} -> {clip(error, 120)}"}


NO_SESSION = "No conversation found with session ID"


def continue_reason(info):
    """Why a finished run should be continued automatically, or None when it really ended."""
    if info.get("failed"):
        return f"the model or agent reported an error: {clip(' '.join(info['failed'].split()), 200)}"
    if info.get("subtype") == "error_max_turns":
        return None  # the user's own step limit
    if not info.get("done"):
        return "the agent process ended without finishing"
    if info.get("subtype") != "success":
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


def tool_preview(content, limit=2000):
    """Keep the last diagnostic even when a command printed a long preamble."""
    text = str(content or "")
    if len(text) <= limit:
        return text
    head = limit // 2
    return f"{text[:head]}\n[... {len(text) - limit} characters omitted ...]\n{text[-(limit - head):]}"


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


class Run:
    """One message's task while it runs: where its output goes, and what the user sends meanwhile.

    Sending a message in Open WebUI while a reply streams (with its message queue off) ends that reply's
    connection and opens a new one. The task keeps running for a short grace period; if the same chat sends a
    message in that time, the message goes to the agent's inbox and the new reply shows the rest of the task.
    """

    def __init__(self, chat_id, emit, inbox):
        self.chat_id, self.inbox = chat_id, Path(inbox)
        self.lock = threading.Lock()
        self.listener, self.detached = emit, None
        self.pending = []  # sent, not yet picked up by the hook
        self.started = time.monotonic()
        self.active = {}
        self.completed = self.errors = 0
        self.wake = threading.Event()
        self.steps = 0
        self.paused = False
        self.halted = False  # /stop: no further agent process for this message
        self.after_pause = 0  # steps the agent started after it was asked to pause
        self.stop = None  # set while an agent process runs: ends it
        self.finished = threading.Event()
        self.closed, self.leftover = False, []  # messages that came in while the task was ending
        self.stuck = Stuck()
        self.mem_step, self.mem_mtime = 0, None  # step of the last notes check, and PROGRESS.md's timestamp then

    def progress(self):
        with self.lock:
            now = time.monotonic()
            parts = [f"{int(now - self.started)}s elapsed", f"{self.completed} finished · errors: {self.errors}"]
            if self.active:
                step, summary, start = next(iter(self.active.values()))
                parts.append(f"Step {step}: {summary} ({int(now - start)}s)")
                if len(self.active) > 1:
                    parts.append(f"{len(self.active)} actions running")
            elif self.paused:
                parts.append("wrapping up")
            else:
                parts.append("waiting for agent output")
            waiting = sum(k == "user" for _, k, _ in self.pending)
            if waiting:
                parts.append(f"{waiting} awaiting delivery")
            return " · ".join(parts)

    def emit(self, event):
        """Sends to whoever follows the task now. A dropped chat starts the grace period instead of a stop."""
        with self.lock:
            if event["type"] == "tool_start":
                self.active[event.get("id")] = (event["step"], event["summary"], time.monotonic())
            elif event["type"] == "tool_end":
                self.active.pop(event.get("id"), None)
                self.completed += 1
                self.errors += int(bool(event.get("is_error")))
            listener = self.listener
        if listener is not None and not listener(event):
            with self.lock:
                if self.listener is listener:
                    self.listener, self.detached = None, time.monotonic()
        return True

    def attach(self, emit):
        with self.lock:
            self.listener, self.detached = emit, None

    def follows(self, emit):
        with self.lock:
            return self.listener is emit

    def gone_for(self):
        with self.lock:
            return 0 if self.detached is None else time.monotonic() - self.detached

    def send(self, text, kind="user"):
        with self.lock:
            if self.closed:
                if kind == "user":
                    self.leftover.append(text)
                return
            self.inbox.mkdir(parents=True, exist_ok=True)
            name = self.inbox / f"{time.time_ns()}.json"
            tmp = self.inbox / f".{name.name}.tmp"
            tmp.write_text(json.dumps({"text": text, "kind": kind}))
            os.replace(tmp, name)
            self.pending.append((name, kind, text))
            if kind == "user":
                self.wake.set()

    def delivered(self):
        """(kind, text) of what the hook has handed to the agent since the last check."""
        with self.lock:
            done, waiting = [], []
            for name, kind, text in self.pending:
                if name.exists():
                    waiting.append((name, kind, text))
                else:
                    done.append((kind, text))
            self.pending = waiting
            return done

    def waiting(self, kind):
        with self.lock:
            return any(k == kind for _, k, _ in self.pending)

    def undelivered(self):
        with self.lock:
            self.pending = []
            self.wake.clear()
            return read_inbox(self.inbox)

    def close(self):
        """Ends the run. What arrived after the last look at the inbox is kept for the reply that sent it."""
        with self.lock:
            self.closed = True
            if not self.halted:
                self.leftover += [t for k, t in read_inbox(self.inbox) if k == "user"]
        self.clear()

    def clear(self):
        read_inbox(self.inbox)
        try:
            self.inbox.rmdir()
        except OSError:
            pass


class Waiting:
    """A chat's messages while another chat's task runs. The newest reply of the chat follows them."""

    def __init__(self):
        self.messages, self.owner, self.cancelled = [], None, False


class Agent:
    kill_seconds = 10  # how long an agent that was told to stop may take before it is killed
    ping_seconds = 5  # how often a running task checks memory and whether the chat is still listening
    retry_seconds = 30  # pause before continuing after the agent process ended without a result
    grace_seconds = 10  # how long a task outlives its chat connection, waiting for a message sent mid-run
    remind_every = 25  # steps without a PROGRESS.md update before the agent is told to write its notes down
    pause_steps = 8  # a pause lets the agent wrap up (save notes, stop what it started, commit); one that keeps working past this is stopped

    def __init__(self, args):
        self.args = args
        self.roots = [Path(os.path.expanduser(r)).resolve() for r in (args.root or ["~"])]
        self.state = State(os.path.expanduser(args.state))
        self.busy = threading.Lock()
        self.procs = set()  # running agent processes, ended when the server stops
        self.runs = {}  # chat id -> Run, while that chat's task runs
        self.waiting = {}  # chat id -> Waiting, while its messages wait for another task to end
        self.queue_lock = threading.Lock()
        self.inbox_dir = Path(os.path.expanduser(args.state)).parent / "inbox"

    def continue_prompt(self, chat_id):
        """The automatic 'continue', plus what already failed in this chat so a summary cannot make it forget."""
        failed = self.state.get(chat_id).get("failed") or []
        if not failed:
            return CONTINUE_PROMPT
        return CONTINUE_PROMPT + "\nThese already failed in this chat; do not retry them:\n" + "\n".join(f"- {f}" for f in failed)

    def hook_settings(self, inbox):
        hook = shlex.join([sys.executable, "-I", os.path.abspath(__file__), "--inbox-hook", str(inbox)])
        hooks = [{"matcher": "*", "hooks": [{"type": "command", "command": hook}]}]
        return json.dumps({"hooks": {"PostToolUse": hooks, "PostToolUseFailure": hooks}})

    def join(self, run, message, default_folder, emit):
        """A message for a chat whose task is running: pass it on, then follow the task in this reply.

        Returns a message that arrived too late for that task, to be run as a new one, or None."""
        word = message.split()[0].lower() if message.split() else ""
        if word == "/stop":
            run.halted = True
            run.wake.set()
            if run.stop:
                run.stop("stopped from the chat with /stop")
            emit({"type": "text", "text": "Stopping the running task. Send `continue` later to pick it up again."})
            emit({"type": "done", "subtype": "command"})
            return None
        if word in ("/cd", "/new"):
            emit({"type": "text", "text": f"A task is running in this chat. Send `/stop` first, then `{word}`."})
        elif message.startswith("/"):
            emit({"type": "text", "text": self.command(run.chat_id, message, default_folder) or HELP})
        else:
            run.send(message)
            how = ("wrap up after its current step: save its progress, stop what it started and report where it stopped"
                   if PAUSE.match(message) else "read this after its current step")
            emit({"type": "text", "text": f"_Sent to the running task (at step {run.steps}); the agent will {how}._"})
        run.attach(emit)
        emit({"type": "status", "text": run.progress()})
        while not run.finished.wait(self.ping_seconds):
            if not run.follows(emit):
                return None  # a newer message took over, or this chat went away too
        if run.leftover and run.follows(emit):
            return "\n\n".join(run.leftover)
        return None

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
            run = self.runs.get(chat_id)
            return self.status_text() + ("\n\n" + run.progress() if run else "")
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
            self.state.update(chat_id, folder=str(path), session_id=None, failed=[])
            return f"Working folder is now `{path}`. A fresh agent session starts with the next task."
        if cmd == "/new":
            self.state.update(chat_id, session_id=None, failed=[])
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
    def _wait_turn(self, chat_id, message, emit):
        """One task at a time; later ones wait their turn instead of being refused.

        Returns (Run, message) with self.busy held, or None when there is nothing to do any more. A message sent
        while the chat waits ends the earlier reply, so it takes the earlier messages over instead of losing them.
        """
        with self.queue_lock:
            entry = self.waiting.setdefault(chat_id, Waiting())
            if message:
                entry.messages.append(message)
            entry.owner = emit
        gone = None  # since when nobody listens
        queued = False
        while True:
            if self.busy.acquire(timeout=0 if not queued else self.ping_seconds):
                if queued:
                    # The chat may have been stopped a moment ago. Its side closes when the next event reaches it.
                    emit({"type": "ping"})
                    time.sleep(0.3)
                with self.queue_lock:
                    mine = entry.owner is emit and not entry.cancelled
                    if mine and self._listening(emit):
                        self.waiting.pop(chat_id, None)
                        if not entry.messages:
                            self.busy.release()
                            return None
                        safe = re.sub(r"[^A-Za-z0-9_-]", "_", chat_id)[:80]
                        run = Run(chat_id, emit, self.inbox_dir / safe)
                        run.clear()  # nothing left over from an earlier task
                        self.runs[chat_id] = run
                        return run, "\n\n".join(entry.messages)
                self.busy.release()
            if entry.owner is not emit or entry.cancelled:
                return None
            if not queued:
                emit({"type": "status", "text": "Queued: another task is running; this one starts when it ends"})
                queued = True
            if emit({"type": "ping"}) and self._listening(emit):
                gone = None
                continue
            gone = gone or time.monotonic()
            with self.queue_lock:
                if entry.owner is emit and time.monotonic() - gone > self.grace_seconds:
                    self.waiting.pop(chat_id, None)
                    return None  # the chat was stopped, and no newer message came
            time.sleep(min(0.2, self.ping_seconds))

    @staticmethod
    def _listening(emit):
        closed = getattr(emit, "closed", None)
        return not (closed and closed())

    def queued_command(self, chat_id, message, default_folder, emit):
        """A command sent while the chat's task waits. Returns True when the task should go on waiting."""
        word = message.split()[0].lower()
        if word == "/stop":
            with self.queue_lock:
                entry = self.waiting.pop(chat_id, None)
                if entry:
                    entry.cancelled = True
            emit({"type": "text", "text": "Removed the waiting task."})
            return False
        emit({"type": "text", "text": self.command(chat_id, message, default_folder) or HELP})
        return True

    def run(self, chat_id, message, default_folder, mode, max_turns, emit):
        """Runs a message as a task. An empty message goes on waiting with what the chat has queued."""
        turn = self._wait_turn(chat_id, message, emit)
        if turn is None:
            return
        run, message = turn
        try:
            self._run(run, message, default_folder, mode, max_turns)
        except Exception as e:
            traceback.print_exc()
            run.emit({"type": "error", "text": f"The PC agent server hit an error: {clip(f'{type(e).__name__}: {e}', 300)}"})
        finally:
            with self.queue_lock:
                self.runs.pop(chat_id, None)
            run.close()
            run.finished.set()
            self.busy.release()

    def _run(self, run, message, default_folder, mode, max_turns):
        chat_id, emit = run.chat_id, run.emit
        folder, err = self.folder_for(chat_id, default_folder)
        if err:
            emit({"type": "error", "text": err})
            return
        mode = self.state.get(chat_id).get("mode") or mode
        mode = mode if mode in MODES else "edit"
        if ORDER.index(mode) > ORDER.index(self.args.max_mode):
            mode = self.args.max_mode
        gate = self.memory_gate()
        if gate:
            emit({"type": "error", "text": gate})
            return
        emit({"type": "status", "text": f"Working in {folder} ({mode})", "folder": str(folder), "mode": mode})
        prompt, auto, stalls, crashes, seconds, info = message, 0, 0, 0, 0, {}
        run.mem_mtime = progress_mtime(folder)
        while True:
            if run.halted:
                emit({"type": "error", "text": "Task stopped: stopped from the chat with /stop."})
                return
            session = self.state.get(chat_id).get("session_id")
            argv = list(self.args.command) + [
                "-p",  # the prompt goes to stdin: as an argument, "- item" reads as an option and 128 KB is the limit
                "--output-format", "stream-json", "--verbose",
                "--permission-mode", MODES[mode],
                "--append-system-prompt", TASK_RULES,
                "--disallowedTools", NO_HUMAN_TOOLS,
                "--settings", self.hook_settings(run.inbox),
            ]
            if int(max_turns or 0) > 0:
                argv += ["--max-turns", str(int(max_turns))]  # 0 or missing = no step limit
            if session:
                argv += ["--resume", session]
            info = self._stream(argv, prompt, folder, chat_id, run, mode)
            with run.lock:
                run.active.clear()
            seconds += info.get("seconds") or 0
            if info.get("stopped") and not run.paused:
                emit({"type": "error", "text": f"Task stopped: {info['stopped']}."})
                return
            late = run.undelivered()  # sent after the agent's last step
            users = [t for k, t in late if k == "user"]
            if users and any(PAUSE.match(m) for m in users) and not run.paused:
                # The agent never saw the pause: give it one turn to wrap up and document.
                run.paused = True
                emit({"type": "text", "text": "_Asking the agent to wrap up and document where it stopped._"})
                emit({"type": "status", "text": "Wrapping up"})
                prompt = inbox_note(late, after_last_step=True)
                continue
            if run.paused and users and not all(PAUSE.match(m) for m in users):
                run.paused, run.after_pause = False, 0  # a new instruction during the wrap-up ends the pause
            if run.paused:
                emit({"type": "text", "text": "_Paused. Send `continue` to pick it up again._"})
                info["done"] = True
                break
            if late:
                kinds = [k for k, _ in late if k != "user"]
                emit({"type": "text", "text": "_Passing on the message you sent while it worked._" if users else NOTICES.get(kinds[0], "")})
                emit({"type": "status", "text": "Passing on your message" if users else "Notes check"})
                prompt = inbox_note(late, after_last_step=True) if len(users) > 1 else "\n\n".join(
                    users + [t for k, t in late if k != "user"]
                )
                stalls = 0
                continue
            if session and not info.get("spoke") and NO_SESSION in (info.get("failed") or "") + info["stderr"]:
                # The agent deletes old sessions. Without this the chat would fail on every message until /new.
                self.state.update(chat_id, session_id=None)
                emit({"type": "text", "text": "_The earlier agent session no longer exists; starting a fresh one in the same folder._"})
                continue
            why = continue_reason(info)
            if not why or self.args.auto_continue <= 0:
                break
            # An automatic continue without one successful tool step made no progress; two in a row end it.
            stalls = stalls + 1 if auto and info.get("done") and not info.get("ok_tools") else 0
            if stalls >= 2:
                info["subtype"] = "stalled"
                emit({"type": "text", "text": "_Not continuing: the last two automatic continues made no progress._"})
                break
            if auto >= self.args.auto_continue:
                info["subtype"] = "retry_limit"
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
                delay = min(self.retry_seconds * 2 ** (crashes - 1), self.retry_seconds * 20)
                deadline = time.monotonic() + delay
                while not run.wake.wait(min(self.ping_seconds, max(0, deadline - time.monotonic()))):
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    emit({"type": "status", "text": f"Agent exited. Retrying in {int(left) + 1}s"})
                    if run.gone_for() > self.grace_seconds:
                        return
                if run.wake.is_set():
                    pending = run.undelivered()
                    if pending:
                        run.paused = any(PAUSE.match(t) for k, t in pending if k == "user")
                        note = inbox_note(pending, after_last_step=True)
                        prompt = note if info.get("spoke") else f"{prompt}\n\n{note}"
                        emit({"type": "status", "text": "Applying your message before retrying"})
                        continue
            if info.get("spoke"):
                prompt = self.continue_prompt(chat_id)
            # else: the agent died before it did anything with the prompt, so send the same one again
        if info.get("done"):
            emit({"type": "done", "subtype": "paused" if run.paused else info.get("subtype"),
                  "turns": info.get("turns"), "seconds": seconds, "steps": run.steps, "errors": run.errors})
        else:
            tail = info.get("failed") or info.get("stderr") or ""
            emit({"type": "error", "text": "The agent ended without a result." + (f"\n{tail}" if tail else "")})

    def _stream(self, argv, prompt, folder, chat_id, run, mode="edit"):
        emit = run.emit
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
        proc = subprocess.Popen(argv, cwd=str(folder), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True, env=env)
        self.procs.add(proc)
        lines, errors = queue.Queue(), collections.deque(maxlen=50)

        def feed():
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except (OSError, ValueError):
                pass  # it ended without reading

        def read_output():
            for line in proc.stdout:
                lines.put(line)
            lines.put(None)

        def read_errors():  # emptied all the time, or an agent that writes a lot there would block
            for line in proc.stderr:
                errors.append(line[:2000])

        readers = [threading.Thread(target=f, daemon=True) for f in (feed, read_output, read_errors)]
        for thread in readers:
            thread.start()

        def output():
            """Lines of the agent. Ends with the agent, also when something it left running holds the pipe open."""
            ended = None
            while not stop.is_set():
                try:
                    line = lines.get(timeout=0.25)
                except queue.Empty:
                    if proc.poll() is not None:
                        ended = ended or time.monotonic()
                        if time.monotonic() - ended > 3:
                            return
                    continue
                if line is None:
                    return
                yield line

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
            # Keeps the connection alive and guards memory. A chat that went away and did not come back with a
            # message within the grace period means the user pressed stop.
            next_update = time.monotonic() + 15
            while proc.poll() is None and not stop.wait(self.ping_seconds):
                if proc.poll() is not None:
                    return
                if time.monotonic() >= next_update:
                    emit({"type": "status", "text": run.progress()})
                    next_update = time.monotonic() + 15
                if self.args.min_avail_mb > 0 and 0 <= mem_available_mb() < self.args.min_avail_mb:
                    kill(f"free RAM fell below {self.args.min_avail_mb} MB")
                    break
                emit({"type": "ping"})
                if run.gone_for() > self.grace_seconds:
                    kill("the chat stopped the task")
                    break

        run.stop = kill
        if run.halted:  # /stop came while the process was being started
            kill("stopped from the chat with /stop")
        threading.Thread(target=watch, daemon=True).start()
        names, steps, inputs, done, blocked = {}, {}, {}, False, 0
        info = {"done": False, "tools": 0, "ok_tools": 0, "last_text": "", "spoke": False}
        try:
            for line in output():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind in ("assistant", "user", "result"):
                    got = run.delivered()
                    users = [t for k, t in got if k == "user"]
                    if users:
                        quoted = "; ".join(" ".join(m.split())[:120] for m in users)
                        emit({"type": "text", "text": f"_The agent got your message: {quoted}_"})
                        if any(PAUSE.match(m) for m in users):
                            run.paused, run.after_pause = True, 0
                    for note_kind in dict.fromkeys(k for k, _ in got if k != "user"):
                        emit({"type": "text", "text": NOTICES.get(note_kind, "")})
                if kind == "system" and event.get("subtype") == "init" and event.get("session_id"):
                    self.state.update(chat_id, session_id=event["session_id"], folder=str(folder))
                elif kind == "system" and "compact" in str(event.get("subtype")):
                    if not run.paused and not run.waiting("memory"):
                        run.send(REREAD_NOTE, kind="memory")
                elif kind == "assistant":
                    info["spoke"] = True
                    for block in (event.get("message") or {}).get("content") or []:
                        if block.get("type") == "text" and block.get("text", "").strip():
                            info["last_text"] = block["text"]
                            emit({"type": "text", "text": block["text"]})
                        elif block.get("type") == "tool_use":
                            info["tools"] += 1
                            info["last_text"] = ""
                            run.steps += 1
                            summary = tool_summary(block.get("name"), block.get("input"))
                            names[block.get("id")], steps[block.get("id")] = (block.get("name"), summary), run.steps
                            inputs[block.get("id")] = block.get("input")
                            emit({"type": "tool_start", "id": block.get("id"), "name": block.get("name"), "step": run.steps,
                                  "summary": summary})
                            if run.paused:
                                run.after_pause += 1
                                if run.after_pause > self.pause_steps:
                                    kill("paused")  # asked to pause, but it kept going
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
                            hit = None
                            if not run.paused:
                                use = block.get("tool_use_id")
                                hit = run.stuck.record(names.get(use, ("", ""))[0], inputs.get(use), content, bool(block.get("is_error")))
                            if not run.paused and run.steps - run.mem_step >= self.remind_every:
                                # Long runs forget: if the notes file has not changed since the last check, say so.
                                stamp = progress_mtime(folder)
                                if stamp == run.mem_mtime and not run.waiting("memory"):
                                    run.send(MEMORY_NOTE.format(n=run.steps - run.mem_step), kind="memory")
                                run.mem_step, run.mem_mtime = run.steps, stamp
                            if hit and not run.waiting("rethink"):
                                run.send(hit["note"], kind="rethink")
                                failed = (self.state.get(chat_id).get("failed") or [])[-14:] + [hit["ledger"]]
                                self.state.update(chat_id, failed=failed)
                            emit({"type": "tool_end", "id": block.get("tool_use_id"),
                                  "name": names.get(block.get("tool_use_id"), ("", ""))[0],
                                  "summary": names.get(block.get("tool_use_id"), ("", ""))[1], "step": steps.get(block.get("tool_use_id")),
                                  "output": tool_preview(content), "is_error": bool(block.get("is_error"))})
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
                    if event.get("is_error") and event.get("subtype") != "error_max_turns":
                        # For example the model server is down. Not an end: wait and try again, like after a crash.
                        problems = event.get("errors") or [event.get("result") or event.get("subtype") or "unknown"]
                        info.update(done=False, failed="; ".join(str(e) for e in problems))
        finally:
            if proc.poll() is None:
                kill(reason[0] if reason else "finished")
            try:
                proc.wait(timeout=self.kill_seconds)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            readers[2].join(timeout=1)
            stderr = "".join(errors).strip()
            self.procs.discard(proc)
        if reason and reason[0] != "finished":
            info["stopped"] = reason[0]
        tail = [l for l in stderr.splitlines() if "unrecognized_model" not in l]
        info["stderr"] = clip("\n".join(tail[-5:]), 800) if tail else ""
        return info


class Handler(http.server.BaseHTTPRequestHandler):
    agent = None
    token = ""
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _auth(self):
        given = self.headers.get("Authorization", "")
        if not self.token or not hmac.compare_digest(given.encode("utf-8", "replace"), f"Bearer {self.token}".encode()):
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

        def closed():
            """True when the other side hung up. A write alone does not notice that the first time."""
            try:
                return bool(select.select([self.connection], [], [], 0)[0]) and not self.connection.recv(1, socket.MSG_PEEK)
            except (OSError, ValueError):
                return True

        emit.closed = closed
        preview = " ".join(message.split())[:80]
        sys.stderr.write(f"chat {chat_id[:8]}: {preview}\n")
        if not message:
            emit({"type": "error", "text": "Empty message."})
            return
        mode, max_turns = str(req.get("mode") or "edit"), req.get("max_turns") or 0
        with self.agent.queue_lock:
            run, waiting = self.agent.runs.get(chat_id), chat_id in self.agent.waiting
        if run is not None:
            late = self.agent.join(run, message, default_folder, emit)
            if late:
                emit({"type": "status", "text": "The task had just ended; starting a new one with your message"})
                self.agent.run(chat_id, late, default_folder, mode, max_turns, emit)
            return
        if waiting and message.startswith("/"):
            if self.agent.queued_command(chat_id, message, default_folder, emit):
                self.agent.run(chat_id, "", default_folder, mode, max_turns, emit)
            else:
                emit({"type": "done", "subtype": "command"})
            return
        if message.split()[0].lower() == "/stop":
            emit({"type": "text", "text": "Nothing is running in this chat."})
            emit({"type": "done", "subtype": "command"})
            return
        if message.startswith("/"):
            reply = self.agent.command(chat_id, message, default_folder)
            if reply is not None:
                emit({"type": "text", "text": reply})
                emit({"type": "done", "subtype": "command"})
                return
        self.agent.run(chat_id, message, default_folder, mode, max_turns, emit)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--inbox-hook"] and len(argv) == 2:
        return inbox_hook(argv[1])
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
    signal.signal(signal.SIGINT, shutdown)
    server = http.server.ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    roots = ", ".join(str(r) for r in Handler.agent.roots)
    print(f"PC agent on {args.host}:{args.port}; folders: {roots}; command: {shlex.join(args.command)}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
