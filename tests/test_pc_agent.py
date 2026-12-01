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
        f.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd()}}) + "\\n")
    task = sys.argv[sys.argv.index("-p") + 1]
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
        hook = settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
        inbox = shlex.split(hook)[-1]
        out({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "id": "w1", "name": "Bash", "input": {{"command": "sleep 2"}}}}]}}}})
        for _ in range(100):
            if os.path.isdir(inbox) and any(n.endswith(".json") for n in os.listdir(inbox)):
                break
            time.sleep(0.05)
        heard = ""
        if task == "listen":
            r = subprocess.run(shlex.split(hook), input=json.dumps({{"hook_event_name": "PostToolUse"}}), capture_output=True, text=True)
            heard = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout.strip() else ""
        out({{"type": "user", "message": {{"content": [{{"type": "tool_result", "tool_use_id": "w1", "content": "slept"}}]}}}})
        if "pause" in heard:
            out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Paused after the sleep."}}]}}}})
        else:
            out({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Heard: " + heard.splitlines()[1] if heard else "Done without news."}}]}}}})
        out({{"type": "result", "subtype": "success", "num_turns": 2, "duration_ms": 500, "session_id": "sess-1"}})
        sys.exit(0)
    if task == "slow":
        time.sleep(1.5)
    if task == "hang":
        open({str(TMP / "hang.pid")!r}, "w").write(str(os.getpid()))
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
    assert statuses[-1].startswith("Done"), statuses
    first = calls()[-1]
    assert first["cwd"] == str(WORK / "proj" / "src"), first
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
    asyncio.run(ask(make_pipe(), "hang", chat="c3", stop_after="Working in"))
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
    assert runs[1]["argv"][runs[1]["argv"].index("-p") + 1] == S.CONTINUE_PROMPT
    assert "--resume" in runs[1]["argv"], "the continue resumes the same session"
    assert "Auto-continue 1" in text and "Done: " in text, text
    assert statuses[-1].startswith("Done"), statuses

    behavior.write_text("announce-forever")
    before = len(calls())
    text, _ = asyncio.run(ask(make_pipe(), "something", chat="c7"))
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
    task = calls()[-1]["argv"][calls()[-1]["argv"].index("-p") + 1]
    assert task == "fix the tests", task


def interrupt_with(task, chat, message):
    """Starts a task, drops its reply the way Open WebUI does when a message is sent mid-run, then sends it."""
    async def go():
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
        while not any("Working in" in s for s in statuses):
            await asyncio.sleep(0.02)
        reply.cancel()  # what Open WebUI does to the streaming reply when a message is sent mid-run
        try:
            await reply
        except asyncio.CancelledError:
            pass
        return await ask(make_pipe(), message, chat=chat)
    return asyncio.run(go())


def test_messages_sent_mid_run_reach_the_agent():
    before = len(calls())
    text, statuses = interrupt_with("listen", "c11", "also check the logs")
    assert "Sent to the running task" in text and "The agent got your message: also check the logs" in text, text
    assert "Heard: - also check the logs" in text, "the hook handed the message to the agent"
    assert "Step 1 · Bash: sleep 2" in text, "the new reply keeps the step number and command"
    assert statuses[-1].startswith("Done"), statuses
    assert len(calls()) - before == 1, "the message joined the running task; nothing restarted"
    assert not S.Handler.agent.runs and not S.Handler.agent.busy.locked()

    text, _ = interrupt_with("listen", "c11", "pause please")
    assert "wrap up after its current step" in text and "Paused after the sleep." in text and "_Paused." in text, text
    assert "Auto-continue" not in text, "a pause is not continued automatically"

    before = len(calls())
    text, _ = interrupt_with("listen-late", "c11", "and write a summary")
    runs = calls()[before:]
    assert len(runs) == 2 and runs[1]["argv"][runs[1]["argv"].index("-p") + 1] == "and write a summary", runs
    assert "Passing on the message" in text, text

    before = len(calls())
    text, _ = interrupt_with("listen-late", "c11", "pause")
    runs = calls()[before:]
    wrap = runs[-1]["argv"][runs[-1]["argv"].index("-p") + 1]
    assert len(runs) == 2 and "Wrap up calmly" in wrap and "PROGRESS.md" in wrap, "a late pause still gets a wrap-up turn"
    assert "_Paused." in text and "Auto-continue" not in text, text

    for m, want in [("pause", True), ("Wait, I need the PC", True), ("stop", True), ("stop now.", True),
                    ("Stop using grep, use rg", False), ("also check the logs", False)]:
        assert bool(S.PAUSE.match(m)) == want, m

    pid_file = TMP / "hang.pid"
    pid_file.unlink(missing_ok=True)
    text, _ = interrupt_with("hang", "c12", "/stop")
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
