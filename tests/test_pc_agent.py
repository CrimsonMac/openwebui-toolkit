"""Tests for the PC Agent pipe and its server. Run: python tests/test_pc_agent.py

The server runs on localhost with a fake agent command that prints Claude Code-style stream-json,
so no model or real agent is involved.
"""

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


S = load("scripts/pc_agent_server.py", "pc_agent_server")
P = load("functions/pc_agent.py", "pc_agent")
S.Agent.ping_seconds = 0.2
S.Agent.retry_seconds = 0.1
S.Agent.grace_seconds = 1
S.Agent.kill_seconds = 1
S.Agent.remind_every = 10_000  # the memory reminder has its own test

TMP = Path(tempfile.mkdtemp())
WORK = TMP / "work"
(WORK / "proj" / "src").mkdir(parents=True)
(TMP / "outside").mkdir()
LOG = TMP / "calls.jsonl"
TOKEN = "t" * 32
(TMP / "token").write_text(TOKEN + "\n")

FAKE = TMP / "fake_agent.py"
FAKE.write_text(textwrap.dedent(f"""
    import json, os, sys, time
    with open({str(LOG)!r}, "a") as f:
        task = sys.stdin.read()
        f.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "prompt": task}}) + "\\n")
    def out(e): print(json.dumps(e), flush=True)
    out({{"type": "system", "subtype": "init", "session_id": "sess-1"}})
    behavior = open({str(TMP / "behavior")!r}).read().strip() if os.path.exists({str(TMP / "behavior")!r}) else ""
    if task == "crash" or (behavior == "crash-once" and "--resume" not in sys.argv):
        sys.exit(1)
    if task == "announce" or behavior == "announce-forever":
        out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Found the files. Let me now run the analysis."}}]}}}})
        out({{"type": "result", "subtype": "success", "num_turns": 1, "duration_ms": 500, "session_id": "sess-1"}})
        sys.exit(0)
    if behavior == "reject-forever":
        out({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "id": "q1", "name": "Bash", "input": {{"command": "adb devices"}}}}]}}}})
        out({{"type": "user", "message": {{"content": [{{"type": "tool_result", "tool_use_id": "q1", "is_error": True,
            "content": "The user doesn't want to proceed with this tool use."}}]}}}})
        out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "I'll wait for approval."}}]}}}})
        out({{"type": "result", "subtype": "success", "num_turns": 1, "duration_ms": 500, "session_id": "sess-1"}})
        sys.exit(0)
    if task.startswith("listen"):
        # Waits for a message sent mid-run, then runs the --settings hook the way Claude Code does after a tool.
        import shlex, subprocess
        settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
        event_name = "PostToolUseFailure" if task == "listen-failure" else "PostToolUse"
        hook = settings["hooks"][event_name][0]["hooks"][0]["command"]
        inbox = shlex.split(hook)[-1]
        out({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "id": "w1", "name": "Bash", "input": {{"command": "sleep 2"}}}}]}}}})
        for _ in range(100):
            if os.path.isdir(inbox) and any(n.endswith(".json") for n in os.listdir(inbox)):
                break
            time.sleep(0.05)
        heard = ""
        if task in ("listen", "listen-failure"):
            r = subprocess.run(shlex.split(hook), input=json.dumps({{"hook_event_name": event_name}}), capture_output=True, text=True)
            heard = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""
        out({{"type": "user", "message": {{"content": [{{"type": "tool_result", "tool_use_id": "w1", "content": "slept", "is_error": task == "listen-failure"}}]}}}})
        if "pause" in heard:
            out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Paused after the sleep."}}]}}}})
        else:
            out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Heard: " + heard.splitlines()[1] if heard else "Done without news."}}]}}}})
        out({{"type": "result", "subtype": "success", "num_turns": 2, "duration_ms": 500, "session_id": "sess-1"}})
        sys.exit(0)
    if task in ("stuck", "forgetful"):
        # The same kind of command fails over and over; the hook shows what the server told the agent meanwhile.
        import shlex, subprocess
        settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
        hook = settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
        heard = []
        for i in range(1, 7):
            cmd = f"frida -p {{1000 + i}} -l x.js | head" if task == "stuck" else f"ls dir{{i}}"
            res = "Attaching...\\nFailed to attach: target terminated with signal 9" if task == "stuck" else "file.txt"
            if task == "forgetful" and i == 2:
                out({{"type": "system", "subtype": "compact_boundary"}})
            out({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "id": f"s{{i}}", "name": "Bash", "input": {{"command": cmd}}}}]}}}})
            out({{"type": "user", "message": {{"content": [{{"type": "tool_result", "tool_use_id": f"s{{i}}", "content": res}}]}}}})
            time.sleep(0.3)
            r = subprocess.run(shlex.split(hook), input=json.dumps({{"hook_event_name": "PostToolUse"}}), capture_output=True, text=True)
            if r.stdout.strip():
                heard.append(json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
        out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Heard: " + (" || ".join(heard) or "nothing")}}]}}}})
        out({{"type": "result", "subtype": "success", "num_turns": 7, "duration_ms": 500, "session_id": "sess-1"}})
        sys.exit(0)
    if behavior == "die-early-once":
        os.remove({str(TMP / "behavior")!r})
        sys.exit(3)
    if behavior == "expired" and "--resume" in sys.argv:
        out({{"type": "result", "subtype": "error_during_execution", "is_error": True, "errors": ["No conversation found with session ID: x"], "session_id": "sess-1"}})
        sys.exit(1)
    if behavior == "backend-down-once":
        os.remove({str(TMP / "behavior")!r})
        out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "API Error: 500 backend down"}}]}}}})
        out({{"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 500 backend down", "session_id": "sess-1"}})
        sys.exit(1)
    if behavior == "turn-limit":
        out({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "id": "m1", "name": "Bash", "input": {{"command": "ls"}}}}]}}}})
        out({{"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 1, "session_id": "sess-1"}})
        sys.exit(1)
    if task == "noisy":
        sys.stderr.write("warning\\n" * 40000)
        sys.stdout.write("5\\n[1]\\n")
        sys.stdout.flush()
        sys.stdout.buffer.write(b"\\xff\\xfe not text\\n")
        sys.stdout.flush()
    if task == "stubborn":
        import signal
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        open({str(TMP / "stubborn.up")!r}, "w").close()
        out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Not listening."}}]}}}})
        time.sleep(60)
    if task == "leaves-child":
        import subprocess
        subprocess.Popen(["sleep", "20"], start_new_session=True)  # keeps stdout open
    if task == "slow":
        time.sleep(1.5)
    if task == "hang":
        open({str(TMP / "hang.pid")!r}, "w").write(str(os.getpid()))
        out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Waiting."}}]}}}})
        time.sleep(60)
    out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Looking."}},
        {{"type": "tool_use", "id": "t1", "name": "Bash", "input": {{"command": "ls -la"}}}}]}}}})
    if task == "blocked":
        out({{"type": "user", "message": {{"content": [{{"type": "tool_result", "tool_use_id": "t1", "is_error": True,
            "content": "This command requires approval"}}]}}}})
    else:
        out({{"type": "user", "message": {{"content": [{{"type": "tool_result", "tool_use_id": "t1",
            "content": [{{"type": "text", "text": "file.txt"}}]}}]}}}})
    out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Done: " + task}}]}}}})
    out({{"type": "result", "subtype": "success", "num_turns": 2, "duration_ms": 1500, "session_id": "sess-1"}})
"""))


class FakeOllama(BaseHTTPRequestHandler):
    loaded = []

    def do_GET(self):
        body = json.dumps({"models": [{"name": n} for n in self.loaded]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


ollama = serve(FakeOllama)
ARGS = S.argparse.Namespace(
    host="127.0.0.1", port=0, token_file=str(TMP / "token"), root=[str(WORK)],
    command=[sys.executable, str(FAKE)], max_mode="edit", state=str(TMP / "state.json"),
    ollama_url=f"http://127.0.0.1:{ollama.server_address[1]}", model="big", min_free_gb=0, min_avail_mb=0, auto_continue=20,
)
S.Handler.agent, S.Handler.token = S.Agent(ARGS), TOKEN
S.Handler.log_message = lambda *a: None
server = serve(S.Handler)
URL = f"http://127.0.0.1:{server.server_address[1]}"


def make_pipe(token=TOKEN, **valves):
    pipe = P.Pipe()
    pipe.valves = pipe.Valves(server_url=URL, token=token, **valves)
    return pipe


async def ask(pipe, text, chat="c1", mode="edit", stop_after=None):
    statuses, out = [], []

    async def emitter(event):
        statuses.append(event["data"]["description"])

    user = {"id": "u", "valves": pipe.UserValves(mode=mode)}
    gen = pipe.pipe({"messages": [{"role": "user", "content": text}]}, __user__=user,
                    __metadata__={"chat_id": chat}, __event_emitter__=emitter)
    async for piece in gen:
        out.append(piece)
        if stop_after and stop_after in "".join(statuses):
            break
    if stop_after:
        await gen.aclose()
    return "".join(out), statuses


def calls():
    return [json.loads(l) for l in LOG.read_text().splitlines()] if LOG.exists() else []


def test_commands_and_folders():
    text, _ = asyncio.run(ask(make_pipe(), "/where"))
    assert str(WORK) in text, text
    text, _ = asyncio.run(ask(make_pipe(), "/ls"))
    assert "proj/" in text, text
    text, _ = asyncio.run(ask(make_pipe(), "/cd proj"))
    assert str(WORK / "proj") in text and "now" in text, text
    text, _ = asyncio.run(ask(make_pipe(), f"/cd {TMP / 'outside'}"))
    assert "outside the allowed folders" in text, text
    text, _ = asyncio.run(ask(make_pipe(), "/cd ../.."))
    assert "outside the allowed folders" in text, text
    text, _ = asyncio.run(ask(make_pipe(), "/where"))
    assert str(WORK / "proj") in text, "a refused /cd must not change the folder"


def test_task_streams_and_resumes_in_the_chosen_folder():
    LOG.unlink(missing_ok=True)
    pipe = make_pipe()
    asyncio.run(ask(pipe, "/cd proj/src", chat="c2"))
    text, statuses = asyncio.run(ask(pipe, "fix the bug", chat="c2", mode="full"))
    assert "Looking." in text and "Done: fix the bug" in text, text
    assert "<details>" in text and "file.txt" in text, "tool output shown in a collapsed section"
    assert "<summary>Step 1 · Bash: ls -la</summary>" in text, "each section names its step and command"
    assert any("Step 1: Bash: ls -la" in s for s in statuses), statuses
    assert any("Step 1 finished" in s for s in statuses)
    assert statuses[-1].startswith("Done"), statuses
    first = calls()[-1]
    assert first["cwd"] == str(WORK / "proj" / "src"), first
    assert S.TASK_RULES in first["argv"]
    assert "--resume" not in first["argv"]
    assert "--max-turns" not in first["argv"], "no step limit by default"
    assert "AskUserQuestion" in first["argv"][first["argv"].index("--disallowedTools") + 1], "tools that wait for a person are off"
    mode = first["argv"][first["argv"].index("--permission-mode") + 1]
    assert mode == "acceptEdits", "full is capped to the server's max mode (edit)"
    asyncio.run(ask(pipe, "and now the tests", chat="c2"))
    second = calls()[-1]
    assert second["argv"][second["argv"].index("--resume") + 1] == "sess-1", second
    asyncio.run(ask(pipe, "/new", chat="c2"))
    asyncio.run(ask(pipe, "again", chat="c2"))
    assert "--resume" not in calls()[-1]["argv"], "/new starts a fresh session"
    text, _ = asyncio.run(ask(make_pipe(show_tool_output=False), "quiet", chat="c2"))
    assert "<details>" not in text
    asyncio.run(ask(make_pipe(max_turns=150), "limited", chat="c2"))
    argv = calls()[-1]["argv"]
    assert argv[argv.index("--max-turns") + 1] == "150", "a limit set in the valves is passed on"


def test_stop_in_the_chat_ends_the_agent():
    pid_file = TMP / "hang.pid"
    pid_file.unlink(missing_ok=True)
    start = time.monotonic()
    asyncio.run(ask(make_pipe(), "hang", chat="c3", stop_after="Working in"))
    assert time.monotonic() - start < 3, "canceling must not wait for the command to finish"
    for _ in range(50):
        if pid_file.exists():
            break
        time.sleep(0.1)
    pid = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("the agent process kept running after the chat stopped")
    assert not S.Handler.agent.busy.locked()


def test_memory_gate_wrong_token_and_tasks():
    ARGS.min_free_gb = 10_000
    FakeOllama.loaded = []
    text, _ = asyncio.run(ask(make_pipe(), "do it", chat="c4"))
    assert "Not starting" in text and "Close programs" in text, text
    FakeOllama.loaded = ["big:latest"]
    text, _ = asyncio.run(ask(make_pipe(), "do it", chat="c4"))
    assert "Done: do it" in text, "a loaded model needs no free-RAM check"
    ARGS.min_free_gb = 0
    text, _ = asyncio.run(ask(make_pipe(token="wrong" * 4), "hi"))
    assert "wrong token" in text, text

    async def task_call():
        out = []
        async for piece in make_pipe().pipe({"messages": [{"role": "user", "content": "title"}]}, __task__="title_generation"):
            out.append(piece)
        return "".join(out)

    before = len(calls())
    assert asyncio.run(task_call()) == ""
    assert len(calls()) == before, "background tasks never reach the agent"
    text, _ = asyncio.run(ask(P.Pipe(), "hi"))
    assert "not set up" in text


def test_mode_per_chat_and_blocked_notice():
    pipe = make_pipe()
    text, _ = asyncio.run(ask(pipe, "blocked", chat="c6"))
    assert "1 step(s) were blocked by the `edit` mode" in text and "/mode full" in text, text
    text, _ = asyncio.run(ask(pipe, "/mode full", chat="c6"))
    assert "at most `edit`" in text, "the server cap applies to /mode too"
    text, _ = asyncio.run(ask(pipe, "/mode read-only", chat="c6"))
    assert "now `read-only`" in text, text
    asyncio.run(ask(pipe, "look", chat="c6", mode="edit"))
    argv = calls()[-1]["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "plan", "the chat's /mode beats the user setting"
    text, _ = asyncio.run(ask(pipe, "/where", chat="c6"))
    assert "mode `read-only`" in text, text
    text, _ = asyncio.run(ask(pipe, "/mode sideways", chat="c6"))
    assert "Modes:" in text


def test_auto_continue():
    try:
        _auto_continue()
    finally:
        (TMP / "behavior").write_text("")
        ARGS.auto_continue = 20


def _auto_continue():
    behavior = TMP / "behavior"
    behavior.write_text("")
    before = len(calls())
    text, statuses = asyncio.run(ask(make_pipe(), "announce", chat="c7"))
    runs = calls()[before:]
    assert len(runs) == 2, "an announcement without action is continued once"
    assert runs[1]["prompt"] == S.CONTINUE_PROMPT
    assert "--resume" in runs[1]["argv"], "the continue resumes the same session"
    assert "Auto-continue 1" in text and "Done: " in text, text
    assert statuses[-1].startswith("Done"), statuses

    behavior.write_text("announce-forever")
    before = len(calls())
    text, statuses = asyncio.run(ask(make_pipe(), "something", chat="c7"))
    assert statuses[-1].startswith("Stopped")
    assert len(calls()) - before == 3, "two continues without progress end it"
    assert "made no progress" in text, text

    behavior.write_text("crash-once")
    asyncio.run(ask(make_pipe(), "/new", chat="c8"))
    before = len(calls())
    text, _ = asyncio.run(ask(make_pipe(), "work", chat="c8"))
    assert len(calls()) - before == 2 and "process ended without finishing" in text and "Done: " in text, text
    behavior.write_text("")

    behavior.write_text("reject-forever")
    before = len(calls())
    text, _ = asyncio.run(ask(make_pipe(), "check devices", chat="c7"))
    assert len(calls()) - before == 3 and "made no progress" in text, "rejected steps are not progress"
    behavior.write_text("")

    ARGS.auto_continue = 0
    before = len(calls())
    asyncio.run(ask(make_pipe(), "announce", chat="c7"))
    assert len(calls()) - before == 1, "0 turns auto-continue off"
    ARGS.auto_continue = 20

    assert P._label(391, 'Bash: adb shell "ps -A | grep x" 2>&1', "Bash", "Exit code 1", True) == \
        'Step 391 · Bash (exit 1, no output): adb shell "ps -A | grep x" 2>&1'
    assert P._label(5, "Bash: git add x", "Bash", "Exit code 128\nfatal: pathspec 'x' did not match", True) == \
        "Step 5 · Bash (failed, exit 128): git add x"
    assert P._label(3, "", "Glob", "", True) == "Step 3 · Glob (failed)"
    assert "‹" in P._label(4, "Bash: cat < in.txt", "Bash", "", False)
    for final, expect in [("All done: 11 files analysed.", None), ("Let me know if you need anything else.", None),
                          ("Should I also decompile the native code?", None), ("Next I'll extract the metadata.", "announcing"),
                          ("Now launching the IL2CPP dump:", "announcing")]:
        why = S.continue_reason({"done": True, "subtype": "success", "last_text": final})
        assert (why is None) if expect is None else (expect in why), (final, why)


def test_second_task_waits_its_turn_and_output_is_short():
    async def both():
        async def later():
            await asyncio.sleep(0.4)  # the slow task holds the agent by then
            return await ask(make_pipe(), "after", chat="c10")

        return await asyncio.gather(ask(make_pipe(), "slow", chat="c9"), later())

    (first, _), (second, statuses) = asyncio.run(both())
    assert "Done: slow" in first and "Done: after" in second, (first, second)
    assert any("Queued" in s for s in statuses), statuses
    assert not S.Handler.agent.procs, "finished agent processes are forgotten"
    text, _ = asyncio.run(ask(make_pipe(tool_output_chars=3), "short", chat="c9"))
    assert "fil\n[... 5 more characters on the PC]" in text, text


def test_only_chat_messages_reach_the_pc_and_hints_are_stripped():
    async def internal(body, metadata):
        out = []
        async for piece in make_pipe().pipe(body, __metadata__=metadata):
            out.append(piece)
        return "".join(out)

    before = len(calls())
    memory_pass = {"messages": [{"role": "user", "content": "Extract lasting facts"}], "stream": False}
    assert asyncio.run(internal(memory_pass, {})) == "", "no chat id: Auto Memory, summaries, actions"
    assert asyncio.run(internal(memory_pass, {"chat_id": "c5"})) == "", "non-streaming calls are internal too"
    assert len(calls()) == before, "internal calls never start a task on the computer"

    hinted = "fix the tests\n\n[Hint: these may fit this message: skills test-writing (load with view_skill first). Use them if they help.]"
    text, _ = asyncio.run(ask(make_pipe(), hinted, chat="c5"))
    task = calls()[-1]["prompt"]
    assert task == "fix the tests", task


async def start_and_drop(task, chat, until):
    """Starts a task and drops its reply, the way Open WebUI does when a message is sent or stop is pressed."""
    statuses = []

    async def emitter(event):
        statuses.append(event["data"]["description"])

    pipe = make_pipe()
    gen = pipe.pipe({"messages": [{"role": "user", "content": task}]}, __user__={"id": "u", "valves": pipe.UserValves()},
                    __metadata__={"chat_id": chat}, __event_emitter__=emitter)

    async def consume():
        async for _ in gen:
            pass

    reply = asyncio.ensure_future(consume())
    while not until(statuses):
        await asyncio.sleep(0.02)
    reply.cancel()
    try:
        await reply
    except asyncio.CancelledError:
        pass


def interrupt_with(task, chat, message, until=lambda statuses: any("Working in" in s for s in statuses)):
    """Starts a task and sends a message while it runs."""
    async def go():
        await start_and_drop(task, chat, until)
        return await ask(make_pipe(), message, chat=chat)
    return asyncio.run(go())


def test_progress_tracks_parallel_actions_and_ordered_corrections():
    run = S.Run("progress", lambda event: True, TMP / "progress-inbox")
    for n in (1, 2):
        run.emit({"type": "tool_start", "id": n, "step": n, "summary": f"Read: item {n}"})
    assert "2 actions running" in run.progress()
    preview = S.tool_preview("start" + "x" * 8000 + "final diagnostic")
    assert preview.startswith("start") and preview.endswith("final diagnostic")
    run.send("use the old file")
    run.send("actually use the new file")
    assert "2 awaiting delivery" in run.progress() and run.wake.is_set()
    note = S.inbox_note(run.undelivered())
    assert note.index("old file") < note.index("new file") and "newest correction" in note
    assert not run.wake.is_set()
    run.emit({"type": "tool_end", "id": 1, "is_error": True})
    assert "Step 2: Read: item 2" in run.progress() and "1 finished" in run.progress()
    hooks = json.loads(S.Handler.agent.hook_settings(run.inbox))["hooks"]
    assert "PostToolUseFailure" in hooks
    run.clear()


def test_messages_sent_mid_run_reach_the_agent():
    before = len(calls())
    text, statuses = interrupt_with("listen", "c11", "also check the logs")
    assert "Sent to the running task" in text and "The agent got your message: also check the logs" in text, text
    assert "Heard: - also check the logs" in text, "the hook handed the message to the agent"
    assert "Step 1 · Bash: sleep 2" in text, "the new reply keeps the step number and command"
    assert statuses[-1].startswith("Done"), statuses
    assert len(calls()) - before == 1, "the message joined the running task; nothing restarted"
    assert not S.Handler.agent.runs and not S.Handler.agent.busy.locked()

    text, statuses = interrupt_with("listen-failure", "c11", "skip the failed step")
    assert "Heard: - skip the failed step" in text
    assert "errors: 1" in statuses[-1]
    text, _ = interrupt_with("listen", "c11", "pause please")
    assert "wrap up after its current step" in text and "Paused after the sleep." in text and "_Paused." in text, text
    assert "Auto-continue" not in text, "a pause is not continued automatically"

    before = len(calls())
    text, _ = interrupt_with("listen-late", "c11", "and write a summary")
    runs = calls()[before:]
    assert len(runs) == 2 and runs[1]["prompt"] == "and write a summary", runs
    assert "Passing on the message" in text, text

    before = len(calls())
    text, _ = interrupt_with("listen-late", "c11", "pause")
    runs = calls()[before:]
    wrap = runs[-1]["prompt"]
    assert len(runs) == 2 and "Wrap up calmly" in wrap and "PROGRESS.md" in wrap, "a late pause still gets a wrap-up turn"
    assert "_Paused." in text and "Auto-continue" not in text, text

    for m, want in [("pause", True), ("Wait, I need the PC", True), ("stop", True), ("stop now.", True),
                    ("Stop using grep, use rg", False), ("also check the logs", False)]:
        assert bool(S.PAUSE.match(m)) == want, m

    pid_file = TMP / "hang.pid"
    pid_file.unlink(missing_ok=True)
    text, _ = interrupt_with("hang", "c12", "/stop", until=lambda _: pid_file.exists() and pid_file.read_text())
    assert "Stopping the running task" in text, text
    pid = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("/stop did not end the agent")
    text, _ = asyncio.run(ask(make_pipe(), "/stop", chat="c12"))
    assert "Nothing is running" in text, text


def test_stuck_detector_counts_repeated_failures():
    St = S.Stuck
    # the same command failing, numbers ignored, even when a pipe hides the exit code
    d = St()
    hits = [d.record("Bash", {"command": f"frida -p {n} -l x.js | head"}, "Failed to attach: timeout was reached", False) for n in (11, 12, 13)]
    assert hits[:2] == [None, None] and hits[2], hits
    assert "Failed approaches" in hits[2]["note"] and "different" in hits[2]["note"] and "never run them again" in hits[2]["note"]
    assert "frida" in hits[2]["ledger"] and "timeout was reached" in hits[2]["ledger"], hits[2]["ledger"]
    assert d.record("Bash", {"command": "frida -p 14"}, "Failed to attach", False) is None, "no second note straight away"
    # six of the last eight attempts with one program, whatever the arguments
    d = St()
    hit = None
    for n in range(6):
        hit = d.record("Bash", {"command": f"adb -s dev shell run{'x' * n}"}, "Exit code 1\nerror", True) or hit
    assert hit and "6 of the last 6 `adb` attempts failed" in hit["note"], hit
    # a success in between resets the same-command count; harmless searches and permission blocks do not count
    d = St()
    assert d.record("Bash", {"command": "make 1"}, "boom", True) is None
    assert d.record("Bash", {"command": "make 1"}, "boom", True) is None
    assert d.record("Bash", {"command": "make 1"}, "ok", False) is None
    assert d.record("Bash", {"command": "make 1"}, "boom", True) is None
    for _ in range(10):
        assert d.record("Bash", {"command": "grep -r error src | head"}, "src/a.c: error handling failed", False) is None
        assert d.record("Bash", {"command": "adb devices"}, "This command requires approval", True) is None
    # the same program coming up again says so
    d = St()
    for _ in range(3):
        d.record("Bash", {"command": "frida a"}, "Failed", True)
    d.cool = 0
    again = None
    for _ in range(3):
        again = d.record("Bash", {"command": "frida a"}, "Failed", True) or again
    assert again and "2th time" in again["note"], again
    assert S.program("cd /x && VAR=1 sudo timeout 30 /usr/bin/frida -p 5 | head") == "frida"
    assert S.program('adb -s 1.2.3.4:5555 shell "ps -A | grep x"') == "adb"


def test_stuck_agent_is_told_to_rethink_and_the_ledger_follows_it():
    text, _ = asyncio.run(ask(make_pipe(), "stuck", chat="c13"))
    assert "Stuck check: the agent was told to stop, write down what failed" in text, text
    heard = text[text.index("Heard: "):]
    assert heard.count("Stuck check:") == 1 and "Failed approaches - do not retry" in heard, heard
    assert "the same command failed 3 times in a row" in heard, heard
    assert "The user sent this" not in heard, "a server note is not presented as the user's message"
    ledger = S.Handler.agent.state.get("c13").get("failed")
    assert ledger and "frida" in ledger[0], ledger
    assert S.Handler.agent.continue_prompt("c13").startswith(S.CONTINUE_PROMPT) and "do not retry them" in S.Handler.agent.continue_prompt("c13")
    assert S.Handler.agent.continue_prompt("nobody") == S.CONTINUE_PROMPT
    asyncio.run(ask(make_pipe(), "/new", chat="c13"))
    assert not S.Handler.agent.state.get("c13").get("failed"), "/new forgets the failures"


def test_long_runs_are_told_to_keep_notes():
    S.Agent.remind_every = 3
    try:
        text, _ = asyncio.run(ask(make_pipe(), "forgetful", chat="c14"))
    finally:
        S.Agent.remind_every = 10_000
    heard = text[text.index("Heard: "):]
    assert "was just summarized" in heard and "read PROGRESS.md" in heard, "after a summary it must re-read its notes"
    assert "steps have passed since PROGRESS.md was last updated" in heard and "Facts:" in heard and "PROGRESS-archive.md" in heard, heard
    assert "Memory check: the agent was told to save or re-read its notes" in text, text
    assert "The user sent this" not in heard
    # a notes file that keeps changing is left alone
    S.Agent.remind_every = 3
    try:
        (WORK / "PROGRESS.md").unlink(missing_ok=True)
        async def touching():
            task = asyncio.ensure_future(ask(make_pipe(), "forgetful", chat="c15"))
            while not task.done():
                (WORK / "PROGRESS.md").write_text(str(time.time_ns()))
                await asyncio.sleep(0.05)
            return await task
        text, _ = asyncio.run(touching())
    finally:
        S.Agent.remind_every = 10_000
        (WORK / "PROGRESS.md").unlink(missing_ok=True)
    assert "steps have passed since" not in text[text.index("Heard: "):], "notes kept up to date need no reminder"


def test_prompt_arrives_whole():
    for text in ("- fix the tests\n- run them", "--permission-mode=bypassPermissions", "x" * 200_000):
        asyncio.run(ask(make_pipe(), text, chat="p1"))
        assert calls()[-1]["prompt"] == text and text not in calls()[-1]["argv"]


def test_failures_do_not_lose_the_task():
    behavior = TMP / "behavior"
    try:
        behavior.write_text("die-early-once")
        before = len(calls())
        text, _ = asyncio.run(ask(make_pipe(), "rename foo to bar", chat="f1"))
        assert [c["prompt"] for c in calls()[before:]] == ["rename foo to bar"] * 2 and "Done: rename foo to bar" in text, text

        behavior.write_text("backend-down-once")
        before = len(calls())
        text, statuses = asyncio.run(ask(make_pipe(), "work", chat="f2"))
        assert len(calls()) - before == 2 and "reported an error: API Error: 500" in text, text
        assert statuses[-1].startswith("Done")

        behavior.write_text("expired")
        S.Handler.agent.state.update("f3", session_id="gone")
        before = len(calls())
        text, _ = asyncio.run(ask(make_pipe(), "go on", chat="f3"))
        runs = calls()[before:]
        assert [c["prompt"] for c in runs] == ["go on"] * 2 and "--resume" not in runs[1]["argv"], runs
        assert "no longer exists" in text and "Done: go on" in text, text

        behavior.write_text("turn-limit")
        before = len(calls())
        text, _ = asyncio.run(ask(make_pipe(max_turns=1), "limited", chat="f4"))
        assert len(calls()) - before == 1 and "(the limit)" in text, text
    finally:
        behavior.write_text("")


def test_odd_agents_cannot_block_the_server():
    text, _ = asyncio.run(ask(make_pipe(), "noisy", chat="o1"))
    assert "Done: noisy" in text, text
    start = time.monotonic()
    text, _ = asyncio.run(ask(make_pipe(), "leaves-child", chat="o2"))
    assert "Done: leaves-child" in text and time.monotonic() - start < 10, text
    start = time.monotonic()
    interrupt_with("stubborn", "o3", "/stop", until=lambda _: (TMP / "stubborn.up").exists())
    while S.Handler.agent.busy.locked() and time.monotonic() - start < 8:
        time.sleep(0.05)
    assert not S.Handler.agent.busy.locked(), "an agent that ignores the stop signal is killed"
    command, ARGS.command = ARGS.command, ["/does/not/exist"]
    try:
        text, _ = asyncio.run(ask(make_pipe(), "hi", chat="o4"))
        assert "hit an error" in text and not S.Handler.agent.busy.locked(), text
    finally:
        ARGS.command = command


def queued_with(messages, chat, stop=False):
    """Another chat's task runs; this chat sends messages one after the other, each ending the reply before it."""
    async def go():
        blocker = asyncio.ensure_future(ask(make_pipe(), "slow", chat=chat + "-other"))
        await asyncio.sleep(0.4)
        dropped = messages if stop else messages[:-1]
        for message in dropped:
            await start_and_drop(message, chat, lambda statuses: any("Queued" in x for x in statuses))
        text = "" if stop else (await ask(make_pipe(), messages[-1], chat=chat))[0]
        await blocker
        return text
    return asyncio.run(go())


def test_waiting_tasks_are_neither_lost_nor_run_after_a_stop():
    before = len(calls())
    text = queued_with(["build the parser", "use python 3.11"], "q1")
    mine = [c["prompt"] for c in calls()[before:] if c["prompt"] != "slow"]
    assert mine == ["build the parser\n\nuse python 3.11"], mine
    assert "Done: build the parser" in text, text

    before = len(calls())
    text = queued_with(["build the lexer", "/where"], "q2")
    mine = [c["prompt"] for c in calls()[before:] if c["prompt"] != "slow"]
    assert mine == ["build the lexer"] and "Working folder" in text and "Done: build the lexer" in text, (mine, text)

    before = len(calls())
    text = queued_with(["build the linker", "/stop"], "q3")
    time.sleep(0.5)
    assert "Removed the waiting task" in text and all(c["prompt"] == "slow" for c in calls()[before:]), text

    before = len(calls())
    queued_with(["delete everything"], "q4", stop=True)
    time.sleep(1.5)
    assert all(c["prompt"] == "slow" for c in calls()[before:]), "a stopped task must not start later"
    assert not S.Handler.agent.waiting and not S.Handler.agent.busy.locked()


def test_message_that_arrives_as_the_task_ends_is_run():
    run = S.Run("late", lambda event: True, TMP / "late-inbox")
    run.send("first")
    run.close()
    run.send("second")
    assert run.leftover == ["first", "second"]
    halted = S.Run("late", lambda event: True, TMP / "late-inbox")
    halted.send("first")
    halted.halted = True
    halted.close()
    assert halted.leftover == []

    # The whole way: the run closes while the reply that sent the message follows it.
    agent, events = S.Handler.agent, []
    run = S.Run("late2", None, TMP / "late-inbox2")
    run.close()
    run.finished.set()
    follow = lambda event: events.append(event) or True
    assert agent.join(run, "and the docs", "", follow) == "and the docs"


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok   ", name)
            except Exception as e:
                failed += 1
                print("FAIL ", name, type(e).__name__, e)
    sys.exit(1 if failed else 0)
