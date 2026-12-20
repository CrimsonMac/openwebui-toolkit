"""
title: PC Agent
author: Crimson
version: 1.6.0
required_open_webui_version: 0.5.0
description: A model entry that hands each message to a terminal coding agent running on your own computer (Claude Code pointed at a local model, for example) and streams back what it does - its replies, the commands it runs and their output. Each chat keeps its own agent session and working folder; pick the folder with /cd. Needs scripts/pc_agent_server.py running on that computer.
"""

import asyncio
import json
import re
import threading
import urllib.error
import urllib.request
from typing import Any, Awaitable, Callable, Literal, Optional

from pydantic import BaseModel, Field


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return "" if content is None else str(content)


# Hints other filters append to the user message (Tool Coach); they name Open WebUI tools the agent does not have.
HINT = re.compile(r"\s*\[Hint: these may fit this message:.*?\]\s*$", re.DOTALL)


EXIT = re.compile(r"^\s*Exit code (\d+)")


def _label(step: int, summary: str, name: str, output: str, failed: bool) -> str:
    """'Step 12 · Bash (failed, exit 1): grep -r foo' - what ran, in which step, and how it ended."""
    tool, _, detail = (summary or name or "tool").partition(": ")
    status = ""
    if failed:
        code = EXIT.match(output or "")
        if code and not output[code.end():].strip():
            # grep, pidof and test end with 1 and print nothing when they find nothing: an answer, not an error.
            status = f" (exit {code.group(1)}, no output)"
        else:
            status = f" (failed, exit {code.group(1)})" if code else " (failed)"
    detail = " ".join(detail.split())
    if len(detail) > 140:
        detail = detail[:139] + "…"
    # Only "<" can break the <summary> tag; a look-alike keeps redirects like 2>&1 readable.
    return (f"Step {step} · {tool}{status}" + (f": {detail}" if detail else "")).replace("<", "‹")


def _fence(text: str) -> str:
    text = text.rstrip() or "(no output)"
    ticks = "```"
    while ticks in text:
        ticks += "`"
    return f"{ticks}\n{text}\n{ticks}"


class Pipe:
    class Valves(BaseModel):
        server_url: str = Field("", description="Address of pc_agent_server.py, e.g. http://192.168.1.10:8765. Required.")
        token: str = Field("", description="The shared secret from the server's token file. Required.")
        default_folder: str = Field("", description="Folder a new chat starts in. Empty = the server's first allowed folder.")
        max_turns: int = Field(0, description="Most agent steps per message; 0 = no limit.")
        show_tool_output: bool = Field(True, description="Show each command and its output in a collapsed section.")
        tool_output_chars: int = Field(
            600, description="How much of each command's output the chat shows. Long overnight tasks run hundreds of commands; keep it short."
        )
        connect_timeout: int = Field(15, description="Seconds to wait for the server to answer.")

    class UserValves(BaseModel):
        mode: Literal["read-only", "edit", "full"] = Field(
            "edit",
            description="read-only: look, no changes. edit: may change files, no commands. full: may run any command. The server may cap this.",
        )
        default_folder: str = Field("", description="Your own starting folder for new chats. Empty = the admin default.")

    def __init__(self):
        self.valves = self.Valves()

    def pipes(self) -> list:
        return [{"id": "pc-agent", "name": "PC Agent"}]

    def _stream(self, payload: dict, queue: "asyncio.Queue", loop: asyncio.AbstractEventLoop, holder: dict) -> None:
        """Runs in a thread: reads the server's JSON lines and hands them to the event loop."""

        def put(item):
            if not holder.get("closed") and not loop.is_closed():
                loop.call_soon_threadsafe(queue.put_nowait, item)

        req = urllib.request.Request(
            self.valves.server_url.rstrip("/") + "/chat",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.valves.token}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.valves.connect_timeout) as resp:
                for line in resp:
                    if holder.get("closed"):
                        break
                    try:
                        put(json.loads(line))
                    except ValueError:
                        continue
        except urllib.error.HTTPError as e:
            put({"type": "error", "text": "The PC agent refused the request (wrong token?)." if e.code == 401 else f"PC agent error {e.code}."})
        except Exception as e:
            if not holder.get("closed"):
                put({"type": "error", "text": f"Cannot reach the PC agent at {self.valves.server_url}: {e}"})
        finally:
            put(None)

    async def pipe(
        self,
        body: dict,
        __user__: Optional[dict] = None,
        __metadata__: Optional[dict] = None,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
        __task__: Optional[str] = None,
    ):
        chat_id = (__metadata__ or {}).get("chat_id")
        if __task__ or not chat_id or body.get("stream") is False:
            # Only a message typed in a chat reaches the PC. Titles, tags and follow-ups (__task__) and
            # internal calls from other filters or actions (Auto Memory, Context Trim summaries, Handoff
            # Brief: no chat id, no streaming) are answered here, so they never start a task on the computer.
            yield ""
            return
        if not self.valves.server_url or not self.valves.token:
            yield "PC Agent is not set up: fill in the server address and token in this function's valves."
            return

        async def status(text: str, done: bool = False):
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": text, "done": done}})

        messages = body.get("messages") or []
        message = next((_text(m.get("content")) for m in reversed(messages) if m.get("role") == "user"), "")
        message = HINT.sub("", message).strip()
        uv = (__user__ or {}).get("valves")
        mode = getattr(uv, "mode", "edit") if uv else "edit"
        user_folder = getattr(uv, "default_folder", "") if uv else ""
        payload = {
            "chat_id": chat_id,
            "message": message,
            "default_folder": user_folder or self.valves.default_folder,
            "mode": mode,
            "max_turns": self.valves.max_turns,
        }

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        holder: dict = {}
        threading.Thread(target=self._stream, args=(payload, queue, loop, holder), daemon=True).start()
        await status("Sending the task to the PC...")
        wrote_text = False
        steps = 0
        started: dict = {}  # tool call id -> (step number, "Tool: what it does")
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                kind = event.get("type")
                if kind == "ping":
                    continue
                if kind == "status":
                    await status(event.get("text", ""))
                elif kind == "text":
                    yield ("\n\n" if wrote_text else "") + event.get("text", "")
                    wrote_text = True
                elif kind == "tool_start":
                    steps = event.get("step") or steps + 1  # the server counts across replies that follow one task
                    started[event.get("id")] = (steps, event.get("summary") or "")
                    await status(f"Step {steps}: {event.get('summary') or event.get('name')}")
                elif kind == "tool_end":
                    step, summary = started.pop(event.get("id"), (event.get("step") or steps, event.get("summary") or ""))
                    outcome = "reported an error" if event.get("is_error") else "finished"
                    await status(f"Step {step} {outcome} · {event.get('name') or 'tool'}")
                    if not self.valves.show_tool_output:
                        continue
                    output = event.get("output", "") or ""
                    label = _label(step, summary, event.get("name") or "", output, bool(event.get("is_error")))
                    limit = max(self.valves.tool_output_chars, 0)
                    if len(output) > limit:
                        if limit >= 80:
                            tail = limit // 2
                            output = output[:limit - tail] + f"\n[... {len(output) - limit} characters omitted ...]\n" + output[-tail:]
                        else:
                            output = output[:limit].rstrip() + f"\n[... {len(output) - limit} more characters on the PC]"
                    yield f"\n\n<details>\n<summary>{label}</summary>\n\n{_fence(output)}\n\n</details>\n"
                elif kind == "error":
                    yield ("\n\n" if wrote_text else "") + f"**{event.get('text', 'Error')}**"
                    wrote_text = True
                    await status("Stopped", done=True)
                elif kind == "done":
                    if event.get("subtype") == "error_max_turns":
                        yield f"\n\n_Stopped after {event.get('turns')} steps (the limit). Send `continue` to go on._"
                    seconds = event.get("seconds")
                    subtype = event.get("subtype")
                    state = "Paused" if subtype == "paused" else "Done" if subtype in ("success", "command", None) else "Stopped"
                    if seconds:
                        state += f" in {seconds} s"
                    if event.get("steps"):
                        state += f" · steps: {event['steps']} · errors: {event.get('errors', 0)}"
                    await status(state, done=True)
        finally:
            # Let the reader close its own socket at the next event or heartbeat.
            # Closing it here can block the event loop while a new reply tries to join.
            holder["closed"] = True
