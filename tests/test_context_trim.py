"""Tests for functions/context_trim.py. Run: python tests/test_context_trim.py

Open WebUI is not needed: the modules the filter imports from it are stubbed, and a small
simulator replays how Open WebUI 0.13 calls a filter: `inlet` then `request` on the first
request of a turn, and `request` again on every tool round, each time with the messages
as the filter left them at the start of the turn plus the new tool messages.
"""

import asyncio
import importlib.util
import json
import sys
import tempfile
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="context_trim_test_")

# --- stub open_webui ---------------------------------------------------------
calls = []
fail_summaries = False


async def fake_completion(request, form, user=None, bypass_filter=False):
    if fail_summaries:
        raise RuntimeError("model down")
    calls.append(form)
    return {"choices": [{"message": {"content": f"<think>hm</think>SUMMARY#{len(calls)}"}}]}


def _mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m
    return m


_mod("open_webui")
_mod("open_webui.env", DATA_DIR=TMP)
_mod("open_webui.utils")
_mod("open_webui.utils.chat", generate_chat_completion=fake_completion)
_mod("open_webui.models")
_mod(
    "open_webui.models.users",
    Users=types.SimpleNamespace(get_user_by_id=lambda i: {"id": i}),
)

spec = importlib.util.spec_from_file_location("context_trim", ROOT / "functions" / "context_trim.py")
ct = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ct)


def request(urls=()):
    state = types.SimpleNamespace(
        MODELS={"big": {"owned_by": "ollama"}, "tiny": {"owned_by": "ollama"}, "cloud": {"owned_by": "openai"}},
        config=types.SimpleNamespace(TASK_MODEL="tiny", TASK_MODEL_EXTERNAL="", OLLAMA_BASE_URLS=list(urls)),
    )
    return types.SimpleNamespace(app=types.SimpleNamespace(state=state))


def convo(turns, size=3000):
    msgs = [{"role": "system", "content": "You are helpful."}]
    for i in range(turns):
        msgs.append({"role": "user", "content": f"question {i} " + "u" * size})
        msgs.append({"role": "assistant", "content": f"answer {i} " + "a" * size})
    msgs.append({"role": "user", "content": "latest question"})
    return msgs


def call(f, hook, msgs, chat_id="c1", req=True, events=None, model="big", **extra):
    body = {"model": model, "messages": [dict(m) for m in msgs], **extra}

    async def emit(e):
        if events is not None:
            events.append(e)

    out = asyncio.run(
        getattr(f, hook)(
            body,
            __user__={"id": "u1"},
            __metadata__={"chat_id": chat_id},
            __request__=(req if not isinstance(req, bool) else request()) if req else None,
            __event_emitter__=emit,
        )
    )
    return out["messages"]


def run(f, msgs, chat_id="c1", **kw):
    return call(f, "inlet", msgs, chat_id, **kw)


def new_filter(**valves):
    f = ct.Filter()
    for k, val in valves.items():
        setattr(f.valves, k, val)
    return f


def est(f, msgs):
    return sum(f._raw_tokens(m) for m in msgs)


def text_of(msgs):
    return "\n".join(ct._text(m.get("content")) for m in msgs)


class Sim:
    """Replays Open WebUI's calls for an agentic chat."""

    def __init__(self, f, chat_id, system="You are an agent.", true_tokens=None, **kw):
        self.f, self.chat_id, self.kw = f, chat_id, kw
        self.system = {"role": "system", "content": system}
        self.history = []  # what the frontend sends back on the next turn
        self.sent = []  # every prompt that went to the model
        self.events = []
        self.true_tokens = true_tokens
        self.n = 0

    def _send(self, hook, msgs):
        out = call(self.f, hook, msgs, self.chat_id, events=self.events, **self.kw)
        return out

    def _model_reads(self, prompt):
        self.sent.append(prompt)
        if self.true_tokens:
            self.f.stream({"usage": {"prompt_tokens": self.true_tokens(prompt)}}, __metadata__={"chat_id": self.chat_id})

    def turn(self, question, rounds, result_size=6000, parallel=1, final="done"):
        self.history.append({"role": "user", "content": question})
        base = self._send("inlet", [self.system] + self.history)
        base = self._send("request", base)
        self._model_reads(base)
        new = []
        for _ in range(rounds):
            ids = []
            for _ in range(parallel):
                self.n += 1
                ids.append(f"call_{self.n}")
            new.append(
                {
                    "role": "assistant",
                    "content": f"step for {ids[0]}",
                    "tool_calls": [{"id": i, "type": "function", "function": {"name": "fetch", "arguments": json.dumps({"q": i})}} for i in ids],
                }
            )
            for i in ids:
                new.append({"role": "tool", "tool_call_id": i, "name": "fetch", "content": f"RESULT {i} START " + ("the page says many things here " * (result_size // 31)) + f" RESULT {i} END"})
            # Open WebUI keeps its own untrimmed list of this turn and hands all of it over each round.
            self._model_reads(self._send("request", base + new))
        new.append({"role": "assistant", "content": f"{final} ({question})"})
        self.history.extend(new)
        return self


def breaks(sent):
    """How often a prompt did not start with the whole previous prompt (= the backend must re-read)."""
    count = 0
    for a, b in zip(sent, sent[1:]):
        if b[: len(a)] != a:
            count += 1
    return count


# --- tests -------------------------------------------------------------------


def test_under_budget_untouched():
    f = new_filter(token_budget=100000)
    msgs = convo(5)
    assert run(f, msgs, "under") == msgs
    assert call(f, "request", msgs, "under") == msgs


def test_has_a_request_hook_for_tool_rounds():
    f = new_filter()
    assert callable(getattr(f, "request", None)), "Open WebUI 0.13 calls `request`, not `inlet`, on tool rounds"
    assert callable(getattr(f, "stream", None))


def test_long_tool_loop_stays_inside_the_budget():
    calls.clear()
    f = new_filter(token_budget=40000, overhead_tokens=0)
    sim = Sim(f, "loop").turn("Audit the whole site and write the report", rounds=60)
    for prompt in sim.sent:
        assert est(f, prompt) <= 40000 * 1.02, est(f, prompt)
        assert any(m["role"] == "user" and "Audit the whole site" in m["content"] for m in prompt), "the request must stay"
        assert prompt[0]["role"] == "system" and prompt[0]["content"].count(ct.NOTE_OPEN) <= 1
        # A tool message is never left without the assistant message that called it.
        for i, m in enumerate(prompt):
            if m["role"] == "tool":
                assert prompt[i - 1]["role"] in ("tool", "assistant") and i > 0
                j = i
                while prompt[j]["role"] == "tool":
                    j -= 1
                assert any(c["id"] == m["tool_call_id"] for c in prompt[j].get("tool_calls", []))
    last = sim.sent[-1]
    assert "RESULT call_60 START" in last[-1]["content"] and len(last[-1]["content"]) > 6000, "newest result is whole"
    assert ct.NOTE_OPEN in last[0]["content"] and "SUMMARY#" in last[0]["content"]
    assert calls, "the removed part of the turn was summarized"
    # The summary is told what the assistant is working on.
    assert "Audit the whole site" in calls[-1]["messages"][1]["content"]


def test_prompt_cache_survives_between_trims():
    f = new_filter(token_budget=40000, overhead_tokens=0)
    sim = Sim(f, "cache").turn("Do the long job", rounds=60)
    trims = sum("shortened" in e["data"]["description"] or "Context trimmed" in e["data"]["description"] for e in sim.events)
    assert breaks(sim.sent) <= trims, (breaks(sim.sent), trims)
    assert trims <= 8, f"{trims} trims in 60 rounds is too many"


def test_next_turn_continues_where_the_loop_stopped():
    calls.clear()
    f = new_filter(token_budget=12000, overhead_tokens=0)
    sim = Sim(f, "nextturn").turn("First job", rounds=40, result_size=3000)
    state = dict(f._get_state("nextturn|big"))
    summaries = len(calls)
    assert state.get("anchor") and state.get("summary")
    before = sim.sent[-1]
    sim.turn("Second job", rounds=1, result_size=200)
    first = sim.sent[len(sim.sent) - 2]
    assert first[: len(before)] == before, "the new turn must start with exactly what the model last read"
    assert len(calls) == summaries, "nothing is summarized again"
    after = f._get_state("nextturn|big")
    assert after.get("anchor") == state["anchor"] and after.get("summary") == state["summary"], "state must not be reset"
    assert "First job" in text_of(first) and "Second job" in text_of(first)


def test_many_turns_keep_a_rolling_summary():
    calls.clear()
    f = new_filter(token_budget=30000, overhead_tokens=0)
    sim = Sim(f, "rolling")
    for i in range(8):
        sim.turn(f"Job number {i}", rounds=12)
    assert len(calls) >= 2
    # Each summary call is handed the previous note.
    assert "SUMMARY#" in calls[-1]["messages"][1]["content"].split("<current_request>")[0]
    for prompt in sim.sent:
        assert est(f, prompt) <= 30000 * 1.02
    assert "Job number 7" in text_of(sim.sent[-1])


def test_running_twice_changes_nothing():
    f = new_filter(token_budget=20000, overhead_tokens=0)
    once = run(f, convo(20), "idem")
    assert ct.NOTE_OPEN in once[0]["content"]
    twice = call(f, "request", once, "idem")
    assert twice == once
    assert call(f, "request", twice, "idem") == once


def test_note_stays_in_place_when_another_filter_writes_after_it():
    f = new_filter(token_budget=20000, overhead_tokens=0)
    once = run(f, convo(20), "order")
    # A filter that runs later (memory, date) appends its own block to the system prompt.
    once[0] = {**once[0], "content": once[0]["content"] + "\n\n<memory>likes tea</memory>"}
    again = call(f, "request", once, "order")
    assert again == once, "the prompt must not change, or the backend re-reads the whole chat"
    # With content given as a list of parts.
    g = new_filter(token_budget=20000, overhead_tokens=0)
    msgs = convo(20)
    msgs[0] = {"role": "system", "content": [{"type": "text", "text": "You are helpful."}]}
    first = run(g, msgs, "orderlist")
    assert ct.NOTE_OPEN in first[0]["content"][-1]["text"]
    assert call(g, "request", first, "orderlist") == first


def test_trims_whole_turns_and_summarizes():
    calls.clear()
    f = new_filter(token_budget=20000, overhead_tokens=0)
    events = []
    msgs = convo(20)
    out = run(f, msgs, "plain", events=events)
    assert out[0]["role"] == "system" and out[0]["content"].startswith("You are helpful.")
    assert "SUMMARY#" in out[0]["content"] and "<think>" not in out[0]["content"]
    assert out[1]["role"] == "user" and out[-1]["content"] == "latest question"
    assert est(f, out) <= 20000 * 0.75, "trims well below the budget, not just under it"
    assert any("Context trimmed" in e["data"]["description"] for e in events)
    # The original list is not modified.
    assert msgs[0]["content"] == "You are helpful."


def test_edited_history_resets_state():
    f = new_filter(token_budget=20000, overhead_tokens=0)
    run(f, convo(20), "edit")
    assert f._get_state("edit|big").get("anchor")
    other = [{"role": "system", "content": "You are helpful."}, {"role": "user", "content": "a new branch"}]
    out = run(f, other, "edit")
    assert out == other
    assert not f._get_state("edit|big").get("anchor")


def test_state_survives_restart_and_old_state_is_ignored():
    f = new_filter(token_budget=20000, overhead_tokens=0)
    msgs = convo(20)
    first = run(f, msgs, "restart")
    again = run(new_filter(token_budget=20000, overhead_tokens=0), msgs, "restart")
    assert again == first

    g = new_filter(token_budget=20000, overhead_tokens=0)
    g._put_state("legacy", {"cut": 12, "fp": "abc", "summary": "old style", "prune": 12})
    h = new_filter(token_budget=20000, overhead_tokens=0)
    out = run(h, convo(3), "legacy")
    assert out == convo(3), "position-based state from before 3.0 must not be applied"


def test_note_is_kept_when_state_is_lost():
    f = new_filter(token_budget=20000, overhead_tokens=0, persist_state=False)
    once = run(f, convo(20), "lost")
    fresh = new_filter(token_budget=20000, overhead_tokens=0, persist_state=False)
    again = call(fresh, "request", once, "lost")
    assert again[0]["content"].count(ct.NOTE_OPEN) == 1 and "SUMMARY#" in again[0]["content"]


def test_summary_failure_points_to_recent_evidence():
    global fail_summaries
    fail_summaries = True
    try:
        f = new_filter(token_budget=20000, overhead_tokens=0)
        events = []
        out = run(f, convo(20), "fail", events=events)
    finally:
        fail_summaries = False
    assert est(f, out) <= 20000
    note = out[0]["content"]
    assert "Summary incomplete" in note and "question 0" not in note
    number = int(note.split("user #")[-1].split(",")[0].split()[0])
    entry = asyncio.run(load_tool().read_chat_message(number, __metadata__={"chat_id": "fail"}))
    assert "question " in entry
    assert call(f, "request", out, "fail") == out
    assert any("summary failed" in e["data"]["description"] for e in events)


def test_failed_refresh_flags_stale_summary_and_respects_disabled_archive():
    f = new_filter(token_budget=20000, overhead_tokens=0, archive=False)
    first = run(f, convo(20), "stale")
    previous = f._get_state("stale|big")["summary"]
    assert previous
    async def down(*args):
        raise RuntimeError("offline")
    f._summarize = down
    out = run(f, first + convo(20)[1:], "stale")
    note = out[0]["content"]
    assert previous in note and "Summary incomplete" in note
    assert "Recent messages" not in note and "still stored" not in note


def test_images_stripped_from_old_messages_only():
    f = new_filter(token_budget=100000, keep_images_in_last=2)
    msgs = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "old", "images": ["AAAA"]},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": [{"type": "text", "text": "mid"}, {"type": "image_url", "image_url": {"url": "data:x"}}]},
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "new", "images": ["BBBB"]},
    ]
    out = run(f, msgs, "img")
    assert "images" not in out[1] and ct.IMAGE_PLACEHOLDER in out[1]["content"]
    assert all(p.get("type") != "image_url" for p in out[3]["content"])
    assert out[5]["images"] == ["BBBB"]
    assert call(f, "request", out, "img") == out


def test_budget_from_context_size():
    f = new_filter()
    assert f._budget(131072) == int(131072 * 0.9) - 8192
    assert f._budget(4096) == int(4096 * 0.9) - 1024
    assert f._budget(0) == 200000 and f._budget(0, ollama=True) == 28000
    f = new_filter(max_reread_seconds=30, read_tokens_per_second=2000)
    assert f._budget(131072) == 60000
    # num_ctx on the request wins.
    f = new_filter(overhead_tokens=0)
    out = run(f, convo(20), "numctx", options={"num_ctx": 16384})
    assert est(f, out) <= 16384 * 0.9 - 4096


class FakeOllama(BaseHTTPRequestHandler):
    loaded = [{"name": "big:latest", "model": "big:latest", "context_length": 24576}]
    shown = {"parameters": "num_batch                      2048\nnum_ctx                        20480\n"}

    def _reply(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._reply({"models": type(self).loaded})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._reply(type(self).shown)

    def log_message(self, *a):
        pass


def test_context_size_is_asked_from_ollama():
    server = HTTPServer(("127.0.0.1", 0), FakeOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        # The request carries no num_ctx (it lives in the Modelfile): a loaded model says what it runs with.
        f = new_filter(overhead_tokens=0)
        assert asyncio.run(f._context_size({"model": "big"}, None, request([url]))) == 24576
        out = run(f, convo(20), "ps", req=request([url]))
        assert 3000 < est(f, out) <= 24576 * 0.9 - 6144, est(f, out)
        # Not loaded: the Modelfile parameters are read.
        FakeOllama.loaded = []
        f = new_filter(overhead_tokens=0)
        assert asyncio.run(f._context_size({"model": "big"}, None, request([url]))) == 20480
        # A custom Open WebUI model is looked up under its base model.
        f = new_filter(overhead_tokens=0)
        wrapped = {"id": "my-agent", "info": {"base_model_id": "big"}}
        assert asyncio.run(f._context_size({"model": "my-agent"}, wrapped, request([url]))) == 20480
        # The valve overrides Open WebUI's connection list.
        f = new_filter(overhead_tokens=0, ollama_url=url)
        assert asyncio.run(f._context_size({"model": "big"}, None, request())) == 20480
    finally:
        FakeOllama.loaded = [{"name": "big:latest", "model": "big:latest", "context_length": 24576}]
        server.shutdown()


def test_unknown_ollama_context_uses_a_small_budget_and_says_so():
    events = []
    f = new_filter(overhead_tokens=0)
    out = run(f, convo(30), "unknown", events=events)  # no Ollama reachable
    assert est(f, out) <= 28000
    assert sum("could not find the context size" in e["data"]["description"] for e in events) == 1
    # A model that is not served by Ollama keeps the large default.
    events.clear()
    out = run(f, convo(30), "cloudchat", events=events, model="cloud")
    assert out == convo(30) and not events


def test_summary_model_choices():
    calls.clear()
    f = new_filter(token_budget=20000, summary_model="task")
    run(f, convo(20), "taskmodel")
    assert calls and all(c["model"] == "tiny" for c in calls)
    assert calls[0]["options"] == {"num_ctx": 32768, "think": False}

    calls.clear()
    f = new_filter(token_budget=20000, summary_model="missing-model")
    run(f, convo(20), "missingmodel")
    assert calls and all(c["model"] == "big" for c in calls), "unknown model falls back to the chat model"

    calls.clear()
    f = new_filter(token_budget=20000)
    run(f, convo(20), "samemodel2", options={"num_ctx": 65536, "num_batch": 2048, "temperature": 0.3})
    assert calls and all(c["options"] == {"num_ctx": 65536, "num_batch": 2048, "think": False} for c in calls), "reuse the chat's load settings"


def test_task_requests_skipped():
    f = new_filter(token_budget=2000)
    body = {"model": "big", "messages": convo(20)}
    out = asyncio.run(f.inlet(dict(body), __metadata__={"chat_id": "t", "task": "title_generation"}))
    assert out["messages"] == body["messages"]
    out = asyncio.run(f.request(dict(body), __metadata__={"chat_id": "t", "task": "title_generation"}))
    assert out["messages"] == body["messages"]


def test_estimate_follows_real_token_counts():
    # The backend counts 30 % more than the estimate, plus 9000 tokens of tool definitions.
    f = new_filter(overhead_tokens=2000)

    def true(prompt):
        return int(est(f, prompt) * 1.3 + 9000)

    ctx = 60000
    sim = Sim(f, "calib", true_tokens=true, options={"num_ctx": ctx})
    sim.turn("Long job", rounds=50, result_size=20000)
    over = [true(p) for p in sim.sent[3:] if true(p) > ctx - 4096]
    assert not over, f"prompts would overflow the context: {over}"
    assert 1.15 <= f._k("big") <= 1.45, f._k("big")
    st = f._get_state("calib|big")
    assert 6000 <= f._overhead(st, "big") <= 14000, f._overhead(st, "big")
    # The learned factor is stored for the next start.
    assert 1.15 <= new_filter()._k("big") <= 1.45


def test_usage_from_a_cut_prompt_is_not_trusted():
    f = new_filter()
    f._pending["cutoff|"] = ("cutoff", "big", 50000.0, False, 60000)
    f.stream({"usage": {"prompt_tokens": 59990}}, __metadata__={"chat_id": "cutoff"})
    assert not f._get_state("cutoff|big").get("sample")
    # Events without usage, or odd shapes, pass through untouched.
    assert f.stream({"choices": []}, __metadata__={"chat_id": "x"}) == {"choices": []}
    assert f.stream("text") == "text"


def test_unread_results_are_never_shortened():
    f = new_filter(token_budget=30000, overhead_tokens=0)
    sim = Sim(f, "parallel").turn("Fetch many pages", rounds=6, parallel=6, result_size=6000)
    last = sim.sent[-1]
    newest = [m for m in last if m["role"] == "tool"][-6:]
    assert all(len(m["content"]) > 6000 for m in newest), "results the model has not answered yet stay whole"


def test_token_estimate_depends_on_what_the_text_is():
    # Real counts from a Qwen tokenizer: prose about 4 characters per token, logs and numbers about 1.5.
    prose = "The filter keeps long chats inside the context window and never loses the thread of the work. " * 100
    log = "\n".join(f"nov 12 03:{i % 60:02d}:17 host proc[{4100 + i}]: task {i * 37} | n_tokens = {90000 + i * 13}, sha256-{i * 2654435761 % 2**64:016x}" for i in range(100))
    numbers = "\n".join(",".join(f"{(i * j * 7.31) % 1000:.3f}" for j in range(1, 9)) for i in range(1, 120))
    assert 3.6 <= len(prose) / ct._count_tokens(prose) <= 5.2
    assert 1.2 <= len(log) / ct._count_tokens(log) <= 2.0
    assert 0.9 <= len(numbers) / ct._count_tokens(numbers) <= 1.4
    # So a tool result full of numbers is cut to fewer characters than one full of prose.
    f = new_filter(token_budget=500000, max_tool_result_tokens=2000)
    def capped(text):
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "go"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "t", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": text * 20}]
        return run(f, msgs, "dense" + str(len(text)))[3]["content"]
    assert len(capped(numbers)) < len(capped(prose)) / 2
    assert ct._count_tokens(capped(numbers)) < 2600 and ct._count_tokens(capped(prose)) < 2600


def test_every_field_counts_toward_the_estimate():
    f = new_filter()
    plain = {"role": "assistant", "content": "ok"}
    heavy = {"role": "assistant", "content": "ok", "reasoning_content": "r" * 30000}
    assert f._raw_tokens(heavy) > f._raw_tokens(plain) + 9000
    pic = {"role": "user", "content": "x", "images": ["A" * 300000]}
    assert f._raw_tokens(pic) < 1200, "base64 image data is not text"


def load_tool():
    spec = importlib.util.spec_from_file_location("chat_history", ROOT / "tools" / "chat_history.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Tools()


def test_skill_catalog_keeps_ids_and_archives_descriptions():
    f = new_filter(token_budget=100000)
    rows = [
        f"<skill>\n<id>skill-{i}</id>\n<name>Title {i}</name>\n"
        f"<description>Find records. {'Details ' * 60}needle-{i}</description>\n</skill>\n"
        for i in range(155)
    ]
    text = "<available_skills>\n" + "".join(rows) + "</available_skills>"
    msgs = [
        {"role": "user", "content": "help"},
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "list_available_skills"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": text},
    ]
    out = call(f, "request", msgs, "catalog")
    index = out[-1]["content"]
    assert all(f"skill-{i} (Title {i}) | Find records." in index for i in range(155))
    assert ct._count_tokens(index) < 8000 and "needle-70" not in index
    assert call(f, "request", out, "catalog") == out
    assert call(f, "request", msgs, "catalog") == out
    found = asyncio.run(load_tool().search_chat_history("needle-70", __metadata__={"chat_id": "catalog"}))
    assert "needle-70" in found
    assert not ct._skill_index(text.replace("<name>", "<unknown>", 1), 30000)
    assert not ct._skill_index(text, 200)
    msgs[1]["tool_calls"][0]["function"]["name"] = "fetch"
    assert "Available skills: view_skill" not in run(f, msgs, "other")[-1]["content"]


def test_huge_tool_result_is_cut_on_arrival_and_stays_readable():
    f = new_filter(token_budget=200000, max_tool_result_tokens=2000)
    page = "PAGE START " + "x" * 50000 + " NEEDLE-4711 " + "y" * 50000 + " PAGE END"
    msgs = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "fetch it"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "fetch", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "fetch", "content": page},
    ]
    out = run(f, msgs, "huge")
    short = out[3]["content"]
    assert len(short) < 7000 and short.startswith("PAGE START") and short.endswith("PAGE END")
    number = int(ct._PRUNED_RE.search(short).group(1))
    assert call(f, "request", out, "huge") == out, "a shortened result is left alone when seen again"
    tool = load_tool()
    meta = {"chat_id": "huge"}
    found = asyncio.run(tool.search_chat_history("NEEDLE-4711", __metadata__=meta))
    assert "NEEDLE-4711" in found and f"Message {number}" in found
    part = asyncio.run(tool.read_chat_message(number, __metadata__=meta))
    assert part.split(":\n", 1)[1].startswith("PAGE START")


def test_shortening_gives_the_same_text_from_either_starting_point():
    f = new_filter(max_tool_result_tokens=2000, pruned_tool_chars=1200)
    m = {"role": "tool", "tool_call_id": "c9", "name": "fetch", "content": "HEAD " + "z" * 80000 + " TAIL"}
    capped = f._shorten("same", m, 6000)
    direct = f._shorten("same", m, 1200)
    via_capped = f._shorten("same", capped, 1200)
    assert direct["content"] == via_capped["content"]
    assert f._shorten("same", direct, 1200) is direct


def test_search_prefers_exact_phrase_then_rare_word():
    tool = load_tool()
    tool._load = lambda _: {
        "1": {"role": "tool", "text": "build " * 300 + "build 4711 completed"},
        "2": {"role": "tool", "text": "build " * 300 + "failed " + "4711 " * 20},
    }
    tool.valves.max_results = 1
    assert "build 4711 completed" in asyncio.run(tool.search_chat_history("build 4711"))
    assert "4711" in asyncio.run(tool.search_chat_history("4711 build"))


def test_removed_messages_stay_searchable():
    f = new_filter(token_budget=20000, overhead_tokens=0)
    msgs = convo(20)
    msgs[1]["content"] = "The door code is 918273. " + msgs[1]["content"]
    out = run(f, msgs, "search")
    assert "918273" not in text_of(out[1:])
    tool = load_tool()
    found = asyncio.run(tool.search_chat_history("door code", __metadata__={"chat_id": "search"}))
    assert "918273" in found


def test_warns_once_when_builtin_compaction_is_active():
    events = []
    f = new_filter(token_budget=100000)
    msgs = [{"role": "system", "content": "Be brief.\n\n[CONVERSATION SUMMARY]\nearlier stuff"}, {"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}, {"role": "user", "content": "more"}]
    run(f, msgs, "builtin", events=events)
    run(f, msgs, "builtin", events=events)
    assert sum("own context compaction" in e["data"]["description"] for e in events) == 1
    events.clear()
    run(f, convo(2), "plain2", events=events)
    assert not events


def _photo(text):
    return {"role": "user", "content": [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}


def _rounds(n, size, start=0):
    out = []
    for i in range(start, start + n):
        cid = f"call{i}"
        out.append({"role": "assistant", "content": "", "tool_calls": [{"id": cid, "function": {"name": "look", "arguments": "{}"}}]})
        out.append({"role": "tool", "tool_call_id": cid, "name": "look", "content": f"result {i} " + "word " * (size // 5)})
    return out


def test_image_in_the_current_request_stays_during_tool_rounds():
    f = new_filter(token_budget=100000)
    base = run(f, [_photo("older picture"), {"role": "assistant", "content": "ok"}, {"role": "user", "content": "a"},
                   {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}, {"role": "assistant", "content": "d"},
                   _photo("read the serial, then look it up")], "photo")
    first = call(f, "request", base, "photo")
    assert [ct._image_count(m) for m in first] == [0, 0, 0, 0, 0, 0, 1]
    for n in (1, 3, 8):
        out = call(f, "request", base + _rounds(n, 200), "photo")
        assert ct._image_count(out[6]) == 1, f"image lost after {n} tool rounds"
        assert out[: len(first)] == first, "the prompt changed during a reply"
    # Even when the work around it is cut away and only the pinned request is left.
    small = new_filter(token_budget=6000, overhead_tokens=0)
    out = call(small, "request", [_photo("read the serial")] + _rounds(20, 3000), "photo-pin")
    assert len(out) < 41 and sum(ct._image_count(m) for m in out) == 1


def test_additions_by_other_filters_do_not_hide_the_cut_point():
    hint = "\n\n[Hint: these may fit this message: tools calc. Use them if they help.]"
    plain = {"role": "user", "content": "what is 3 * 5678?"}
    assert ct._key(plain) == ct._key({"role": "user", "content": plain["content"] + hint})
    assert ct._key(plain) == ct._key({"role": "user", "content": plain["content"] + hint + "\n\n[Sent at 10:15 EET]"})
    photo = _photo("what is this?")
    ruled = {**photo, "content": photo["content"] + [{"type": "text", "text": "[Image rules: report only what is clearly visible.]"}]}
    assert ct._key(photo) == ct._key(ruled)
    asked = {"role": "user", "content": "/remember I use Debian"}
    stored = {"role": "user", "content": "I use Debian\n\n[This was saved to global memory. Confirm in one short sentence.]"}
    assert ct._key(asked) == ct._key(stored)
    assert ct._key({"role": "user", "content": "see [Hint: my own note]"}) != ct._key({"role": "user", "content": "see"})

    f = new_filter(token_budget=12000, overhead_tokens=0)
    history, resets = [], 0
    for turn in range(25):
        history.append({"role": "user", "content": f"what is {turn} * 5678?"})
        before = f._get_state("coach|big").get("dropped") or 0
        base = run(f, history, "coach")
        resets += (f._get_state("coach|big").get("dropped") or 0) < before
        base = [{**m, "content": m["content"] + hint} if m["role"] == "user" and "[Hint:" not in m["content"] else m for m in base]
        call(f, "request", base, "coach")
        new = _rounds(1, 2000, turn)
        call(f, "request", base + new, "coach")
        history += new + [{"role": "assistant", "content": f"done {turn} " + "text " * 300}]
    assert before > 0 and resets == 0, f"trim state was lost {resets} times"


def test_message_too_long_to_fit_is_archived_and_cut_once():
    calls.clear()
    events = []
    f = new_filter(token_budget=30000, overhead_tokens=0)
    words = " ".join(f"item{i}" for i in range(18000))
    paste = [{"role": "system", "content": "s"}, {"role": "user", "content": "Check this list: " + words}]
    base = run(f, paste, "paste", events=events)
    assert est(f, base) <= 30000 and any("too long" in e["data"]["description"] for e in events)
    number = int(ct._SQUEEZED_RE.search(base[1]["content"]).group(1))
    assert f._archives["paste"]["data"][str(number)]["text"] == paste[1]["content"]
    prev = call(f, "request", base, "paste")
    for n in range(1, 13):
        out = call(f, "request", base + _rounds(n, 600), "paste")
        assert out[: len(prev)] == prev, f"prompt cache broken in round {n}"
        prev = out
    assert not calls, "small tool rounds must not trigger summaries"
    # The next turn starts from the full paste again and must give the same prompt.
    assert run(f, paste + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "next"}], "paste")[1] == base[1]


def test_two_models_in_one_chat_do_not_share_a_cut_point():
    def summaries(models):
        calls.clear()
        f = new_filter(token_budget=12000, overhead_tokens=0)
        history = {m: [] for m in models}
        for turn in range(20):
            for m in models:
                history[m].append({"role": "user", "content": f"question {turn}"})
                run(f, history[m], "duo" + "".join(models), model=m)
                history[m].append({"role": "assistant", "content": f"{m} answer {turn} " + "text " * 700})
        return len(calls)

    assert summaries(["big", "tiny"]) <= 2 * summaries(["big"]) + 1


def test_side_by_side_usage_goes_to_the_right_model():
    f = new_filter(overhead_tokens=0)
    msgs = convo(5)
    for model, mid in (("big", "m1"), ("tiny", "m2")):
        body = {"model": model, "messages": [dict(m) for m in msgs]}
        asyncio.run(f.inlet(body, __user__={"id": "u1"}, __metadata__={"chat_id": "sbs", "message_id": mid}, __request__=request()))
    f.stream({"usage": {"prompt_tokens": 11000}}, __metadata__={"chat_id": "sbs", "message_id": "m1"})
    assert f._get_state("sbs|big")["sample"]["actual"] == 11000
    assert not f._get_state("sbs|tiny").get("sample")


def test_state_from_before_3_2_is_still_used():
    f = new_filter(token_budget=20000, overhead_tokens=0)
    run(f, convo(20), "upgrade")
    old = f._state_path("upgrade|big")
    Path(old).rename(f._state_path("upgrade"))
    g = new_filter(token_budget=20000, overhead_tokens=0)
    assert g._get_state("upgrade|big").get("anchor")


def test_summary_covers_everything_and_fits_the_model():
    f = new_filter()
    msgs = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"MSG{i:04d} " + "some words here " * 60} for i in range(1200)]
    chunks, complete = f._chunks(msgs, 24000)
    assert complete and len(chunks) <= ct.MAX_SUMMARY_CHUNKS
    joined = "".join(chunks)
    assert "MSG0000" in joined and "MSG1199" in joined
    # A flood that cannot fit says so instead of dropping the start silently.
    calls.clear()
    few, complete = f._chunks(msgs * 8, 1000)
    assert not complete and len(few) == ct.MAX_SUMMARY_CHUNKS

    code = "x = {'a': [1, 2, 3], \"b\": f(0x1F, 42)};\n" * 80
    for ctx in (16384, 32768):
        calls.clear()
        g = new_filter(overhead_tokens=0)
        run(g, [m for i in range(60) for m in ({"role": "user", "content": f"{i} {code}"}, {"role": "assistant", "content": f"{i} ok {code}"})]
            + [{"role": "user", "content": "go"}], f"code{ctx}", options={"num_ctx": ctx})
        assert calls
        for form in calls:
            size = sum(ct._count_tokens(m["content"]) for m in form["messages"])
            assert size + form["max_tokens"] <= ctx, (ctx, size)


def test_temporary_chats_leave_nothing_on_disk():
    before = set(Path(TMP).rglob("*.json"))
    f = new_filter(token_budget=8000, overhead_tokens=0)
    out = run(f, convo(20), "local:abc")
    assert len(out) < 42
    assert {p for p in Path(TMP).rglob("*.json") if p.name != "calibration.json"} <= before


def test_requests_without_a_chat_id_do_not_mix_users():
    f = new_filter(token_budget=8000, overhead_tokens=0)

    def send(user, msgs):
        body = {"model": "big", "messages": [dict(m) for m in msgs]}
        return asyncio.run(f.inlet(body, __user__={"id": user}, __metadata__={}, __request__=request()))["messages"]

    assert "<context_note>" in text_of(send("alice", convo(20)))
    assert "<context_note>" not in text_of(send("bob", convo(1)[:2] + [convo(20)[39]]))


def test_damaged_archive_is_kept_aside():
    f = new_filter(token_budget=8000, overhead_tokens=0)
    run(f, convo(20), "damaged")
    path = Path(f._archive_path("damaged"))
    path.write_text(path.read_text()[:-20])
    g = new_filter(token_budget=8000, overhead_tokens=0)
    run(g, convo(30)[:-1] + [{"role": "user", "content": "a different ending"}], "damaged")
    assert list(path.parent.glob(path.name + ".corrupt-*")), "the damaged file must survive"
    assert json.loads(path.read_text())


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"FAIL  {name}: {type(e).__name__}: {e}")
    sys.exit(1 if failed else 0)
